# GitHub PR Reviewer

Create an automation that reviews GitHub pull requests when the configured
review label is applied.

## Trigger

This skill is activated by:

- `/pr-reviewer:setup`

## Features

- Starts reviews from the configured label event; deployments may also enable
  reviewer-request events
- Skips dependency installation, builds, and test commands for documentation-only
  pull requests, verifying documentation claims against the checked-out source
  instead; trusted code-changing reviews still run focused tests and avoid
  reinstalling dependencies or rerunning unchanged full suites within one
  conversation
- Pre-fetches the changed-file summary and capped patch excerpts into the
  prompt (and classifies a deterministic review tier: `docs`, `small`,
  `standard`, or `deep`, overridable via `review_tier` or per-repository
  `review.review_tier`) so the agent starts from a scoped snapshot and refreshes
  mutable GitHub state once before publishing. `prefetch_review_context: false`
  disables the snapshot fetch for deployments that prefer agent-side discovery.
- Gates each scheduled review on the current head's GitHub-required checks
  before starting an agent, read through the `isRequired` signal, so an optional
  workflow that fails cannot block a mergeable head: a completed `failure`,
  `cancelled`, or `timed_out` required check blocks the review, and a `queued`,
  `in_progress`, or not-yet-reported required check exits with a clear
  waiting-on-checks outcome instead of holding a slot. If the required-check
  signal is unavailable the gate falls back to every current-head check run and
  workflow run, including a workflow that fails before creating any check run;
  an explicit `bypass_check_gate` setting can temporarily skip this gate for all
  eligible pull requests
- Dispatches an explicit `all-hands-bot` review request even when required CI is
  red or pending; the CI gate applies to scheduled discovery
- Ignores checks and workflow runs recorded for an obsolete head, so a stale
  failure cannot block the push that fixed it
- Explicit reviewer requests include draft PRs in both event mode and scheduled
  scans; drafts without a request or trigger label remain excluded
- Resumes an outstanding reviewer request on the next scheduled scan once the
  requested head's checks are green, so a request that arrives during CI is not
  lost; the explicit-request event path is kept for event-only deployments
- Reviews open, non-draft PRs that nobody requested on a scheduled scan once
  their current head is green and carries no review yet, keyed by
  repository/PR/head so a repeat scan never duplicates a conversation or review
  and a changed head becomes eligible again
- Records a durable per-PR/head review lifecycle (`review-lifecycle-<uuid5>` in
  Automation KV) with CAS dispatch leases, generation tracking, terminal
  completed/stale states, and requeue support. Completed heads are not
  reprocessed by repeated scans/labels unless a human clarification reopens
  them; a new head increments generation and becomes eligible, and stale heads
  are marked stale. The lifecycle marker/completed timestamp is updated when the
  review completion handler reconciles a submitted review, while existing
  review markers remain the idempotent publication trail.
- Examines the whole unrequested backlog on each scheduled scan, while the
  global `max_new_per_run` quota limits only newly created review conversations;
  blocked or pending heads consume no launch slot
- Posts no managed gate comment for an unrequested PR that is merely red or
  pending - the comment answers an explicit request, so a scan over a large
  backlog cannot storm the PRs with comments
- Names the retry the deployment actually has in the waiting comment: a
  scheduled scan where a cron trigger exists, and removing and re-requesting the
  bot where only the event trigger does
- Rewrites its own managed gate comment in place when the retry wording changes,
  so switching a deployment from the event trigger to a cron scan updates the
  outstanding-request explanation instead of leaving the old instruction
- Watches several repositories from a single automation, each with its own state
- Bounds a scheduled scan to a small, configurable number of new review
  conversations across all repositories (default 2), draining the oldest
  outstanding reviewer requests first and reaching the rest on later scans
- Processes each review request or label application idempotently
- Supports re-review by requesting the bot again or re-applying the label. Each
  explicit request refreshes mutable GitHub state (head, PR body, reviews,
  comments, review requests, linked issues, and current-head checks) instead of
  trusting what an earlier turn observed, so a same-head re-review sees a linked
  issue that has since gained or lost readiness, or a check that has since moved.
  Repository analysis already done, such as reading `AGENTS.md`, is retained
- Suppresses stale reviews when the PR head commit changes mid-review
- Hands the agent the reviewed commit already checked out, and removes that
  checkout when the review ends, so nothing accumulates between runs
- Publishes a real pull request review, with inline comments where a finding
  maps to a changed line, and verifies on GitHub that it landed
- Requires live evidence from the real app before approving a user-visible UI
  change when the repository's guidance demands it: unit tests, CSS-token
  assertions, generated mockups, and reconstructed captures cannot substitute.
  Missing evidence yields a COMMENT review that names the gap, so no approval
  and no maintainer handoff
- Ends each published review, publication notice, and error comment with the LLM
  profile and model of the conversation that wrote it:
  `LLM profile: <profile> · Model: <model>`. The deterministic script appends
  the footer, never the agent. With default agent publication, it updates only
  a review whose hidden run marker names that conversation, so automations that
  share a bot account cannot relabel each other's reviews. Opt-in worker
  publication formats the claimed conversation's footer before its durable
  publication intent is saved. The catalog worker records each review's
  server-derived metadata or an explicit `unknown` fallback in its
  automation-scoped KV store before updating the review; only that record,
  never an agent-written footer, establishes
  attribution. It keeps those values if the agent profile changes later; a
  failed lookup is logged and never holds up the verdict or maintainer handoff.
  Failed lookups and uncertain KV writes are reconciled against the saved
  metadata; failure on one review does not prevent the worker from correcting
  other owned reviews.
  The first tuple, including an `unknown` fallback, is retained for that review.
  If KV cannot establish or validate a tuple, the edit is skipped and logged.
  The manual upload flow retries a failed lookup or edit on its next poll
- Posts acknowledgement comments with AI disclosure
- Configurable review tone and polling schedule
- Optional human handoff after an exact-head approval or a maintainer-decision
  scope stop, only when a same-repository closing issue is successfully fetched
  and labeled `priority:medium` or `priority:high`. The scanner ranks the
  configured maintainers by recent commits to changed paths, then by their open
  GitHub review-request count, and requests one without merging the PR. Use at
  least two repository collaborators so a maintainer can author a PR without
  leaving the handoff roster empty.

## Shared repository registry

Reviewer bundle **1.12.3** accepts a `repositories` array in its rendered
`config.json`. Each entry names one independent GitHub repository. A single
Automation and Reviewer profile can serve the whole array:

```json
{
  "github_token_secret": "GITHUB_REVIEWER_TOKEN",
  "require_explicit_github_token": true,
  "review_only_labeled_prs": false,
  "bypass_check_gate": false,
  "max_new_per_run": 2,
  "repositories": [
    {
      "id": "project-one",
      "repository": "example-org/project-one",
      "enabled": true,
      "labels": {"pull_request": "review-one"},
      "reviewer_login": "example-review-bot",
      "secret_refs": {"reviewer": "GITHUB_REVIEWER_TOKEN"},
      "review": {"review_tone": "concise", "maintainers": "alice,bob"}
    },
    {
      "id": "project-two",
      "repository": "example-org/project-two",
      "enabled": true,
      "labels": {"pull_request": "review-two"},
      "reviewer_login": "example-review-bot",
      "review": {"review_tone": "thorough", "maintainers": "carol,dave"}
    }
  ]
}
```

IDs must be unique lowercase identifiers; GitHub repository names must be
unique ignoring case. Entries require an explicit boolean `enabled`, a
`labels.pull_request`, and a `reviewer_login`. Additional Platform registry
fields such as the Issue label, branch policy, and Developer secret reference
are accepted and remain available to their owning workers.

The optional `review` object supports `review_tone` (`concise`, `thorough`, or
`friendly`) and comma-separated `maintainers`. Omitted review settings inherit
the top-level values. The label controls event-triggered reviews. The global
`max_new_per_run` budget spans all repositories. Registry settings never change
module globals, so a queued review retains the policy of its source repository.

Two optional top-level settings control intake and CI behavior:

- `review_only_labeled_prs: true` restricts scheduled discovery to pull requests
  carrying that repository's configured review label. Without it, the normal
  scheduled backlog and outstanding-review-request behavior remains enabled.
- `bypass_check_gate: true` skips the deterministic CI gate for every eligible
  pull request, including failed or pending checks. It defaults to `false` and
  should only be enabled as an explicit, temporary deployment policy.

The label event is checked in both the Automation filter and the worker. The
worker accepts the GitHub webhook's `label` object and OpenHands' normalized
event shape, which may leave the updated label only in `pull_request.labels`.
Scheduled scans still require the label when `review_only_labeled_prs` is on.

## Bundle versioning

The catalog version and `setup.bundle.version` must match. Increment both for
every change to a shipped bundle file; never reuse a version for different
archive contents. Build from a specific source commit, record the archive
SHA-256 and uploaded bundle ID, and keep the previously assigned upload
available until the candidate passes setup and a real trigger. If deployed
behavior differs from source, inspect the uploaded archive, port the required
fix to the source, and build a new version. The platform deployment runbook
documents readback and rollback.

Setup downloads the pinned SDK and Tools wheels using the Agent Server secret
`SDK_REPO_READ_TOKEN`. The downloader verifies both wheel hashes and rewrites
the requirements to absolute `file://` URLs before pip installs with hash
checking. Keep the release tag and expected hashes aligned in the downloader
and requirements file; do not replace the SDK download secret with the
Reviewer GitHub API token.

The entire array is validated before scanning. Disabled entries are skipped;
an invalid entry or duplicate stops the scan. All entries use the shared
Reviewer credential, which must have access to every enabled repository and
authenticate as its configured `reviewer_login`. If `secret_refs.reviewer` is
present, it must match the selected top-level (or CLI) secret name. Registry
mode always requires that explicit secret and never falls back to a connected
account.

Webhook events for unknown or disabled repositories are ignored before GitHub
operations, including pending publication reconciliation. Malformed event
payloads fail instead of becoming scheduled scans. Supplied PR base-repository
metadata must match the configured repository; a fork head is still allowed.
Scheduled scans and events for matching repositories reconcile pending work.

Scan cursors, delegated conversation subjects, and structured publication
records and markers remain scoped to their source repository and PR. Equal PR
numbers and head SHAs in different repositories cannot share a publication.
The production catalog Reviewer always uses restricted worker-owned
publication; it does not fall back to agent-side publication.

Legacy `repos: ["owner/repo"]` and single `repository` configurations remain
supported with their shared top-level settings. When `repositories` is present,
it is authoritative and does not fall back to legacy fields. The catalog form
continues to render legacy `repos`; deployment tooling supplies the registry
array when building a shared managed bundle. For event deployments, configure
the host's event filter to admit enabled repositories and their reviewer
identities; the worker enforces its own allow-list as well.

## Prerequisites

The catalog worker starts each review conversation from the automation's
agent profile, which the server resolves. Its footer reads the model back from
that conversation, so a reused conversation reports the LLM it actually runs,
and takes the LLM profile name from the agent profile while it is still at its
launch revision (`unknown` once the profile has been edited since).
For local ACP profiles, the model is the server's reported session model;
without that metadata it is `unknown`, since the configured override and
`acp-managed` placeholder do not establish which model produced the review.

The manual upload flow reports `default` and the concrete model from the
server settings it already uses to start the conversation. That label describes
the settings source; it does not infer a named profile from the active-profile
pointer.

Set `GITHUB_REVIEWER_TOKEN` in OpenHands Settings -> Secrets. The token
must be able to read the repositories and their contents, read issue events,
write issue comments, and **write pull request reviews** — the review is
published and the optional human reviewer is requested through the pull request
API, so read-only pull request access is not enough.

On OpenHands Cloud and Enterprise, configure this explicit secret even when
GitHub is connected under Settings -> Integrations. Reviewer will not fall back
to the connected account, so a missing secret cannot silently reuse its
identity. The delegated review conversation receives only the configured
Reviewer token secret. Set the requested reviewer to the login returned by
`GET /user` for `GITHUB_REVIEWER_TOKEN`.

### Identity for formal approvals

GitHub does not let a pull request author approve their own pull request. The
identity is the account returned by `GET /user` for the Reviewer credential,
not the secret's name. For a formal `APPROVED` review, that account must differ
from the PR author and from the Developer identity. A dedicated GitHub bot
account with its own token works; a second human is not required. Give that
account pull-request write access to each connected repository, and save its
token as `GITHUB_REVIEWER_TOKEN`. Developer uses `GITHUB_DEVELOPER_TOKEN`.
The provisioned Developer and Reviewer workers require these explicit secrets;
they do not fall back to the connected GitHub account. This worker resolves its
credential through `GET /user`; GitHub App installation tokens are not supported
unless that identity check succeeds. App-token creation and renewal are not
managed by this integration.

If Reviewer and the PR author resolve to the same GitHub login, the worker
stops before starting a review, reports the identity conflict, and leaves the
trigger pending. It does not turn an attempted approval into a `COMMENTED`
review. Verify the identity with the `curl` check above; changing the secret
name alone does not change the account. After saving the Reviewer token,
reapply the trigger label or request Reviewer again to start a fresh run.

## Quick Start

Ask OpenHands for either trigger mode:

> "Set up a PR review automation for my `myorg/backend` and `myorg/frontend`
> repos when `all-hands-bot` is requested, using concise reviews."

After setup, request the configured bot on a pull request to queue a review. To
request another review later, request the bot again. Scheduled installations
can instead use a configured label and re-apply it for another review.

## Untrusted heads

A pull request from a fork, or from an author without write access to the
repository, is still reviewed, but that review never runs the pull request's
code and reads repository guidance from the base branch.
See [SKILL.md](SKILL.md#untrusted-heads).

## See Also

- [SKILL.md](SKILL.md) - Full setup workflow reference

## Mandatory restricted worker publication

The production catalog `worker.py` always launches the Reviewer with an
enforced Agent Server allowlist and publishes the agent's structured JSON result
itself. The Reviewer receives only `FinishTool` and the registered
`read_only_file_editor` tool, with `allowed_skill_names=[]`; MCP tools,
browser, terminal, writable file editing, shell, network access, plugin/workspace
Skills, and direct GitHub publication are unavailable. The agent receives no
GitHub token or other conversation secrets. The trusted worker fetches PR
metadata and changed files, downloads the exact head into an isolated prepared
checkout, verifies the Agent Server runtime capabilities, and publishes through
the GitHub integration.

The worker validates `head_sha`, `code_assessment` (`clean`,
`material_findings`, `inconclusive`), `merge_readiness` (`ready`, `blocked`,
`unknown`), summary, findings, and evidence. It chooses the event and footer.
Only clean, ready results approve; the authenticated Reviewer identity must
differ from the PR author. A self-authored PR stops with an identity error
before publication. Missing merge requirements are not code defects. Invalid,
incomplete, errored, or unverifiable results never approve.
**Published findings are in the body, not inline threads.**

Before launch, the worker verifies that Agent Server advertises the required
launch additions, supports an empty Skill allowlist, has the
`read_only_file_editor` tool registered, and reports `openhands-tools >=
1.69.4`. The bundle pins the released SDK and Tools 1.69.4 wheels
(`openhands_sdk-1.69.4-py3-none-any.whl` SHA-256
`ece6295eb7299d1552b09f893fbe6ba526a74fc708882d4270c6b490370d362f`;
`openhands_tools-1.69.4-py3-none-any.whl` SHA-256
`8332d0ee18b17da8269cba42b964c1b662c5b810dd0f03192919f4067422e3cf`), and the
serving Agent Server must have the same or newer runtime installed. The worker
also verifies the server-resolved agent after creation before allowing its
first model turn, and never attaches to an existing conversation whose
restricted tool and Skill configuration cannot be proven. An incompatible or
legacy conversation is replaced with a fresh restricted conversation.

The publisher appends the claimed conversation's profile/model metadata before
saving its publication intent. Receipt recovery uses that saved body, so a later
profile edit cannot relabel the review. An unavailable metadata read is logged
and leaves publication and handoff available.

### Operator prerequisites

- Bundle `publication.py`, `agent_conversation.py`, and `worker.py`. Run
  periodic scans alongside event intake. Both recover finished conversations
  before selecting new work.
- No separate coordination secret is required. The worker uses the run's
  existing Automation identity (`automation_id` from `AUTOMATION_EVENT_PAYLOAD`),
  `AUTOMATION_API_URL`, and the existing Automation KV authentication
  (`AUTOMATION_KV_TOKEN`, or the runtime Automation API credential where a KV
  token is not injected). Each Automation instance therefore has its own
  isolated KV namespace, and repository/PR keys keep repositories isolated
  within it. Missing or invalid identity/authentication fails before review
  work starts; it never falls back to agent-side publication.
- Keep the Reviewer's GitHub write credential exclusively in the worker
  environment/secret store. Never pass `GITHUB_REVIEWER_TOKEN` into the agent
  conversation.
- Verify Agent Server exposes execution status,
  `/api/conversations/{id}/agent_final_response` returning `response`,
  `/api/tools/`, `/server_info`, and the required launch additions. Only
  `finished` results are used; no workspace-file transport is supported.
- Set `scan_window: true` for the VM's rotating discovery window of ten unrequested
  PRs. Explicit candidates bypass this window. Automatic maintainer handoff for
  both approvals and scope stops requires a successfully fetched same-repository
  closing issue labeled `priority:medium` or `priority:high`. Missing links,
  missing priority labels, low/normal priorities, unresolved references, and PR
  references do not qualify. One qualifying issue permits handoff even when
  other references are low-priority or missing. Non-404 lookup errors propagate
  without requesting a review. Existing manual review requests are unchanged.

### Recovery and limits

Time-limited locks (leases) coordinate work for each repository/PR/reviewer.
The head, latest request and label events, and latest non-bot clarification
identify a work version (generation) across triggers.

Intent is recorded before starting a conversation or POSTing a review. Lost
publication responses/receipts trigger a search by exact marker, account, and
head. **An empty search never permits retrying an uncertain POST.** Completed or
rejected generations stay recorded.

Transient conversation start failures, conversations that end in `error` or
`stuck`, and active records whose conversation never appeared after a short
grace window are retried with a fresh restricted conversation, up to two
attempts per work generation. Simple reviews follow the same four states
(`active`, `retry`, `posting`, `published`) with no extra approval workflow; a
new request, label event, clarification, or head SHA creates a new generation.
Invalid results remain quarantined until a new generation or explicit operator
repair. Handoff intent is retained: crashes during handoff require operator
reconciliation. Inspect `review-work-*` records in the Automation's own KV
namespace before manual repair. Never delete uncertain POST intents just because
a review is not yet visible.

Publication is **not guaranteed exactly once**. GitHub cannot reject a review POST
based on an expired lease or require the head to remain unchanged. The worker pins
`commit_id` and rechecks the head, but a push can still race the POST. JSON validation
cannot prove that written evidence claims are true.
