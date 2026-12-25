# GitHub Issue to PR

Create an automation that implements GitHub issues when a configurable trigger
label is applied, and opens the pull request for you.

## Trigger

This skill is activated by:

- `/issue-to-pr:setup`

## Features

- Implements an issue on demand by watching for a GitHub label event
- Uses Task Understanding to infer whether an issue needs planning or implementation
- Starts implementation only for an `execute` decision; investigation,
  proposal, clarification, and approval decisions do not start a Developer
  conversation
- For a `plan` decision, investigates the repository and posts proposed changes,
  ordered steps, dependencies, risks, open questions, and acceptance criteria on
  the original issue
- Planning conversations have only read-only repository search tools; they do
  not edit files, create commits, or open pull requests
- Watches several repositories from a single automation, each with its own state
- Processes each label application exactly once, with persistent state
- Re-runs on demand by removing and re-applying the label, on a fresh branch
- Clones the default branch for the agent, and removes the clone when the task
  ends, so nothing accumulates between runs
- Lets the agent open the pull request, and opens it in Python when the agent did not
- Opens draft pull requests by default, titled `[#42] <issue title>`, with the
  agent's summary and `Closes #42` in the body
- Comments on the issue when work starts, when it finishes, and when it does not
- Posts the agent's answer instead of a pull request when it made no changes
- Caps how many conversations one poll starts, so a labelled backlog does not
  start dozens at once

## What the agent is told, and what it can reach

The prompt names the repository, the issue number and title, and its URL. The
agent fetches the description, the discussion, and anything they link to itself -
a copy pasted at dispatch would already be stale, and it would stop where the
issue's own text stops.

Reading that needs credentials, so the conversation is handed exactly one secret,
`GITHUB_DEVELOPER_TOKEN`, and none of the deployment's MCP servers.
`AGENT_SECRET_NAMES` is an allow-list, so the rest of the secret store stays out
of reach of a conversation whose instructions came from an issue. Set it to `[]`
for public repositories if you would rather it held nothing.

The agent commits, pushes its branch, and opens the pull request itself, so it
appears as soon as the agent stops instead of waiting for the next poll. The
script verifies that on GitHub rather than trusting the agent's word, and opens
the pull request itself when the agent did not - a failed push or a dead
conversation never loses the work. `origin` carries no credential, so each GitHub
command has to name `GITHUB_DEVELOPER_TOKEN`, which the SDK injects only
into a command that mentions it and masks in the output.

## Two setup paths

The `/issue-to-pr:setup` conversation substitutes the constants at the top of
`scripts/main.py` and uploads the result. The catalog entry
(`automations/catalog/github-issue-to-pr/`) ships the same script unmodified as
a **bundle** and renders a `config.json` beside it from the setup form, which the
script loads over those constants. Both paths produce the same automation: a
tarball the automation service runs on a cron, not a prompt handed to an agent.

## Prerequisites

Set `GITHUB_DEVELOPER_TOKEN` in OpenHands Settings -> Secrets. The token
must be able to read the repositories, read and write issues (for the progress
comments), **write contents** (to push the branch), **write pull requests**, and
carry the **`workflow` scope** - an issue asking for a CI change makes the agent
touch `.github/workflows/`, and GitHub rejects the entire push from a token
without it.

Developer uses this explicit token secret in Cloud and Enterprise too; it does
not fall back to the connected GitHub account. Reviewer uses the separate
`GITHUB_REVIEWER_TOKEN`. The GitHub actors behind those tokens must differ for
formal approvals. A dedicated bot account is sufficient; a second human is not
required. Reviewer verifies its authenticated login against each PR author.

The automation runtime must have `git` available; the script clones, commits, and
pushes with it.

The configured `github_token_secret` also needs read access to the private
Platform fork. Bundle setup uses it to fetch and SHA-256 verify the pinned Task
Assessment wheel before installing dependencies.

The current bundle is version `1.3.2`. It installs hash-pinned SDK and Task
Assessment wheels from the `slcosentino1` fork releases. The dispatcher checks
the Agent Server OpenAPI contract for per-conversation tool and Skill
allowlists and fails closed if either is missing. The serving Agent Server must
have a compatible SDK/Tools runtime installed; the SDK wheels alone do not
update the server running the automation. OpenHands Cloud currently fails
closed for planning until its conversation API supports the same restrictions.

## Quick Start

Ask OpenHands:

> "Set up an issue-to-PR automation for my `myorg/backend` repo using the
> `openhands` label."

After setup, apply the configured label to an issue to queue an implementation.
To ask for another attempt later, remove and re-apply the label.

## See Also

- [SKILL.md](SKILL.md) - Full setup workflow reference
- [references/state-schema.md](references/state-schema.md) - State document and
  task lifecycle

## Catalog worker guidance

The catalog worker (`scripts/worker.py`) first classifies each eligible Issue
with Task Understanding. A `plan` decision mounts a temporary read-only archive
at the scanned base SHA, runs the packaged `implementation-planning` Skill with
restricted OpenHands tools, and publishes the validated result on that Issue.
Only `execute` retains the existing Developer delivery path. Other assessment
decisions are deferred without starting a Developer conversation. The legacy
implementation prompts still ask Developer to read repository and scoped
`AGENTS.md` instructions and invoke relevant available Skills. If the trusted
runtime supplies non-empty `AUTOMATION_ODD_GUIDANCE`, it appends that guidance to
both initial implementation and PR revision prompts; when absent, no ODD
section is added. The implementation path is unchanged by the planning Skill
allowlist.

This prompt behavior is recovered from checkpoint
`54b2e3ff0ac570b63012f411746728855a2e9f68` (parent
`6e2837f642bd0e3655e95c548e5ae2170444bb10`). The existing shared dispatcher,
workspace behavior and dependency setup are retained. No historical Reviewer or
Feedback Bridge changes are imported by this recovery.

## Updating the planning bundle

Planning spans the Platform package, the SDK/Agent Server launch contract, and
this Extensions bundle. Update them in this order:

1. Release the SDK and matching Agent Server image with per-conversation tool
   and Skill allowlists. Verify the installed server exposes both fields and
   enforces them on the resolved Agent.
2. Release the Platform `openhands-task-assessment` wheel with its catalog and
   both Skills. Record the immutable wheel URL and SHA-256.
3. In `skills/github/scripts/automation-runtime/pyproject.toml`, pin the
   compatible SDK/Tools versions and the Platform wheel. Regenerate
   `uv.lock` and the hash-locked `requirements.txt` using the commands in the
   runtime README. Resolve the private Task Assessment wheel from the downloaded
   artifact, but keep its canonical release URL and hash in committed files.
   Keep `setup.sh` installing with `pip --require-hashes`.
4. Update `skills/github-issue-to-pr/scripts/worker.py` and its tests, then
   increment both `setup.bundle.version` and the top-level `version` in
   `automations/catalog/github-issue-to-pr/manifest.json`. Check that every
   uploaded file in `setup.bundle.files` names the intended source.
5. Run `npm run build:automations` to regenerate
   `automations/catalog-index.js` and `automations/bundle-index.js`. Upload the
   new bundle only after the runtime artifacts are available.
6. After upload, verify the Automation is assigned to that bundle and read
   back its saved repositories, active state, and trigger label. Then run a
   disposable Issue: Task Understanding must infer a plan, publish it to the
   original Issue, and leave the repository, commits and PRs untouched. Confirm
   `execute` still follows the existing implementation path separately.

### Published runtime artifacts

These direct wheel pins are the runtime inputs for bundle `1.3.2`:

| Package | Release artifact | SHA-256 |
| --- | --- | --- |
| `openhands-sdk` `1.69.4` | [SDK release](https://github.com/slcosentino1/software-agent-sdk-private/releases/tag/v1.69.4) | `ece6295eb7299d1552b09f893fbe6ba526a74fc708882d4270c6b490370d362f` |
| `openhands-tools` `1.69.4` | [SDK release](https://github.com/slcosentino1/software-agent-sdk-private/releases/tag/v1.69.4) | `8332d0ee18b17da8269cba42b964c1b662c5b810dd0f03192919f4067422e3cf` |
| `openhands-task-assessment[agent]` `0.2.0` | [Private Platform release](https://github.com/slcosentino1/openhands-engineering-platform/releases/tag/task-assessment-v0.2.0) | `7359774c7a37c86c109e7820023d528fc8e206ae384170a415b90febd7baa93a` |

The wheels are pinned by immutable release URLs and hashes in
`skills/github/scripts/automation-runtime/pyproject.toml`; `uv.lock` and
`requirements.txt` carry the resolved transitive dependencies and their hashes.
CI requires the `SDK_REPO_READ_TOKEN` Actions secret in this repository. The
Issue-to-PR and PR Reviewer runtimes also need an Agent Server secret named
`SDK_REPO_READ_TOKEN` with read access to the private SDK repository so setup
can fetch and verify those wheels.
The serving Agent Server runtime is a separate artifact and must expose the
compatible `openhands-tools` version before the first real Issue run.
Publishing the SDK wheels does not publish or update the Agent Server runtime.

Source provenance: SDK PR [#1](https://github.com/slcosentino1/software-agent-sdk-private/pull/1)
merged at `9472c0a719fc988adc0efb1cd2c315dd354cbbfd`; version bump commit
`aa38f81d` prepared release `v1.69.0`. Release `v1.69.4` is built from SDK
`main` commit `fd1339f10459070b233f436bbd66e03ece6795e7`. Platform PR
[#32](https://github.com/slcosentino1/openhands-engineering-platform/pull/32)
merged at `0b305d1b187783d2921e21e3d1fa96ffbb1b21a4` and produced release
`task-assessment-v0.2.0`. Track the Agent Server runtime separately from these
package releases; do not start the real Issue run until a compatible runtime is
deployed.
