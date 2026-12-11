"""Select ready GitHub work and delegate each subject to a sandboxed agent."""

import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import agent_conversation
import main as workflow
from agent_conversation import AgentConversationDispatcher
from github_client import (
    GitHubRepository,
    is_cloud_run,
    run_repositories,
    safe_error_summary,
)


class IssueToPR(GitHubRepository):
    name = "github-issue-to-pr"

    def _task_assessment_runtime(self, issue, base_branch, base_sha):
        """Build the existing Platform interpreter for one Issue delivery."""
        from task_assessment import (
            CapabilityEnvironment,
            CatalogCapabilitySelection,
            DefaultAssessmentPolicy,
            ExecutorReference,
            OpenHandsConversationAssessmentModel,
            TaskAssessmentEngine,
            TaskAssessmentInterpreter,
            TaskReference,
            TaskRequest,
            load_bundled_skill,
            load_capability_catalog,
        )

        catalog = load_capability_catalog()
        digest = self._issue_digest(issue)
        conversation_id = lambda stage: uuid5(
            NAMESPACE_URL,
            f"{self.dispatcher.automation_id}:{self.repository}:"
            f"{issue['number']}:{digest}:{stage}",
        )
        task = TaskReference(
            source="github_issue",
            reference=issue.get("html_url")
            or f"https://github.com/{self.repository}/issues/{issue['number']}",
            original_request=(
                f"{issue.get('title') or 'Untitled issue'}\n\n{issue.get('body') or ''}"
            ),
            context=json.dumps(
                {
                    "repository": self.repository,
                    "base_branch": base_branch,
                    "base_sha": base_sha,
                    "issue_number": issue["number"],
                },
                sort_keys=True,
            ),
        )
        request = TaskRequest(task=task)
        understanding_skill = load_bundled_skill("task-understanding")
        planning_skill = load_bundled_skill("implementation-planning")
        from openhands.tools.preset.planning import register_planning_tools

        register_planning_tools()
        assessment_model = OpenHandsConversationAssessmentModel(
            self.dispatcher,
            understanding_skill,
            conversation_id_factory=lambda: conversation_id("assessment"),
        )
        engine = TaskAssessmentEngine(
            CatalogCapabilitySelection(catalog), DefaultAssessmentPolicy()
        )
        interpreter = TaskAssessmentInterpreter(assessment_model, catalog, engine)
        executor = ExecutorReference(
            "openhands_agent_server", "POST /api/conversations/{conversation_id}/run"
        )
        initial_environment = CapabilityEnvironment(
            available_executors=frozenset({executor}),
            executable_executors=frozenset({executor}),
            satisfied_preconditions=frozenset(
                {
                    "agent_server.dispatch_adapter.configured",
                    "skill.implementation-planning.available",
                }
            ),
            granted_permissions=frozenset({"repository.read"}),
        )
        return (
            interpreter,
            planning_skill,
            request,
            initial_environment,
            conversation_id,
            ExecutorReference,
            CapabilityEnvironment,
        )

    @staticmethod
    def _issue_digest(issue):
        content = {
            "title": issue.get("title") or "",
            "body": issue.get("body") or "",
            "labels": sorted(label["name"] for label in issue.get("labels", [])),
        }
        return hashlib.sha256(
            json.dumps(content, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    def _plan_cache_key(self, issue):
        digest = self._issue_digest(issue)
        return f"issue-plan-{hashlib.sha256(self.repository.encode()).hexdigest()[:12]}-{issue['number']}-{digest}"

    def _repository_workspace(self, base_sha):
        """Mount a bounded, read-only source archive in the Agent Server workspace."""
        if is_cloud_run():
            raise RuntimeError(
                "Read-only Issue planning is unavailable on Cloud until restricted "
                "conversation workspaces are supported"
            )
        workspace_root = self.workspace.resolve()
        workspace_root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(
            prefix="issue-planning-", dir=workspace_root
        )
        root = temporary.name
        request = urllib.request.Request(
            f"https://api.github.com/repos/{self.repository}/tarball/{base_sha}",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                archive_bytes = response.read(512 * 1024 * 1024 + 1)
            if len(archive_bytes) > 512 * 1024 * 1024:
                raise RuntimeError(
                    "repository archive exceeds the 512 MiB planning limit"
                )
            with tarfile.open(
                fileobj=io.BytesIO(archive_bytes), mode="r:gz"
            ) as archive:
                archive.extractall(root, filter="data")
            roots = list(Path(root).iterdir())
            if len(roots) != 1 or not roots[0].is_dir():
                raise RuntimeError("GitHub returned an unexpected repository archive")
            checkout = roots[0]
            for path in sorted(checkout.rglob("*"), reverse=True):
                if path.is_symlink():
                    continue
                path.chmod(0o555 if path.is_dir() else 0o444)
            checkout.chmod(0o555)
            return temporary, str(checkout)
        except BaseException:
            temporary.cleanup()
            raise

    def post_issue_comment(self, issue_number, body):
        return self.comment(issue_number, body)

    @staticmethod
    def _cleanup_repository_workspace(temporary, workspace_path):
        checkout = Path(workspace_path)
        for path in sorted(checkout.rglob("*"), reverse=True):
            if path.is_symlink():
                continue
            path.chmod(0o700 if path.is_dir() else 0o600)
        checkout.chmod(0o700)
        temporary.cleanup()

    def _configured_issue_numbers(self, key, default=None):
        """Read a validated, optional Issue-number scope from the bundle config."""
        value = self.config.get(key, default)
        if value is None:
            return None
        if (
            not isinstance(value, list)
            or any(type(number) is not int or number < 1 for number in value)
            or len(set(value)) != len(value)
        ):
            raise ValueError(f"{key} must be a list of unique positive Issue numbers")
        return frozenset(value)

    def _route_ready_issue(self, issue, repository_id, base_branch, base_sha):
        issue_allowlist = self._configured_issue_numbers("issue_number_allowlist")
        if issue_allowlist is not None and issue["number"] not in issue_allowlist:
            print(
                json.dumps(
                    {
                        "repository": self.repository,
                        "issue": issue["number"],
                        "disposition": "issue_number_not_allowlisted",
                    }
                ),
                flush=True,
            )
            return
        cache_key = self._plan_cache_key(issue)
        if agent_conversation._kv_request(cache_key, "GET"):
            print(
                json.dumps(
                    {
                        "repository": self.repository,
                        "issue": issue["number"],
                        "disposition": "plan_already_published",
                    }
                ),
                flush=True,
            )
            return

        (
            interpreter,
            planning_skill,
            request,
            initial_environment,
            conversation_id,
            ExecutorReference,
            CapabilityEnvironment,
        ) = self._task_assessment_runtime(issue, base_branch, base_sha)
        from task_assessment import assess_task

        assessment = assess_task(interpreter, request, initial_environment)
        next_action = assessment.assessment.next_action.value
        if next_action == "execute":
            planning_only = self._configured_issue_numbers(
                "planning_only_issue_numbers", []
            )
            if issue["number"] in planning_only:
                print(
                    json.dumps(
                        {
                            "repository": self.repository,
                            "issue": issue["number"],
                            "disposition": "planning_only_guard_blocked_execute",
                        }
                    ),
                    flush=True,
                )
                return
            self._submit(
                repository_id,
                issue,
                f"{self.config.get('branch_prefix', workflow.BRANCH_PREFIX)}-{issue['number']}",
                base_branch,
                base_sha,
            )
            return
        if next_action != "plan":
            print(
                json.dumps(
                    {
                        "repository": self.repository,
                        "issue": issue["number"],
                        "disposition": "assessment_deferred",
                        "next_action": next_action,
                    }
                ),
                flush=True,
            )
            return

        temporary, workspace_path = self._repository_workspace(base_sha)
        cleanup_workspace = True
        try:
            self.dispatcher.verify_restricted_launch_support()
            executor = ExecutorReference(
                "openhands_agent_server",
                "POST /api/conversations/{conversation_id}/run",
            )
            environment = CapabilityEnvironment(
                available_executors=frozenset({executor}),
                executable_executors=frozenset({executor}),
                satisfied_preconditions=frozenset(
                    {
                        "context.sufficient_for_plan",
                        "workspace.target_repository_mounted",
                        "workspace.read_only_policy_verified",
                        "skill.implementation-planning.available",
                        "agent_server.planning_tool_allowlist_verified",
                        "agent_server.dispatch_adapter.configured",
                    }
                ),
                granted_permissions=frozenset({"repository.read"}),
            )
            from task_assessment import (
                OpenHandsImplementationPlanner,
                assess_github_issue_and_plan,
            )

            planner = OpenHandsImplementationPlanner(
                self.dispatcher,
                planning_skill,
                conversation_id_factory=lambda: conversation_id("planning"),
                workspace_path=workspace_path,
            )
            result = assess_github_issue_and_plan(
                interpreter,
                request,
                environment,
                planner,
                repository=self.repository,
                github_client=self,
                assessment=assessment,
            )
            if result.plan is None:
                print(
                    json.dumps(
                        {
                            "repository": self.repository,
                            "issue": issue["number"],
                            "disposition": "plan_not_executable",
                            "reasons": [
                                rejection.reason
                                for rejection in result.assessment.rejected_candidates
                            ],
                        }
                    ),
                    flush=True,
                )
                return
            agent_conversation._kv_request(
                cache_key,
                "PUT",
                {"state": "published", "issue": issue["number"]},
            )
            print(
                json.dumps(
                    {
                        "repository": self.repository,
                        "issue": issue["number"],
                        "disposition": "plan_published",
                    }
                ),
                flush=True,
            )
        except Exception:
            try:
                status, _response, _skills = self.dispatcher.assessment_snapshot(
                    str(conversation_id("planning"))
                )
            except Exception:  # noqa: BLE001 - preserve workspace if status is unknown
                status = "unknown"
            cleanup_workspace = status in {
                "finished",
                "error",
                "stuck",
                "cancelled",
                "missing",
            }
            raise
        finally:
            if cleanup_workspace:
                self._cleanup_repository_workspace(temporary, workspace_path)

    def _workspace_instructions(self, branch, revision):
        token = self.token_name
        if revision:
            checkout = f"check out the existing remote branch `{branch}`"
        else:
            checkout = (
                f"create and check out `{branch}` from the repository's base branch"
            )
        if is_cloud_run():
            # OpenHands initializes a Git repository in a conversation's working
            # directory, so the repository cannot be cloned into it.
            return (
                "Clone the repository into a new directory with "
                f"`GH_TOKEN=${{{token}}} gh repo clone {self.repository} repo` and "
                f"work inside it, then {checkout}. "
                "Keep the remote free of embedded credentials."
            )
        return (
            "The workspace starts empty. Clone the repository into it with "
            f"`GH_TOKEN=${{{token}}} gh repo clone {self.repository} .`, then {checkout}. "
            "Keep the remote free of embedded credentials."
        )

    def _prompt(self, issue, branch, base_branch, base_sha, *, revision=None):
        review_label = self.config.get("review_label", "openhands-review")
        prompt = workflow._build_implementation_prompt(
            self.repository,
            issue,
            {
                "id": issue.get("updated_at", "?"),
                "created_at": issue.get("updated_at", "?"),
            },
            branch,
            base_branch,
            base_sha,
            workspace_instructions=self._workspace_instructions(branch, revision),
            github_token_secret=self.token_name,
        )
        if odd_guidance := os.environ.get("AUTOMATION_ODD_GUIDANCE", "").strip():
            prompt += "\n\n## OpenHands Development Discipline (ODD)\n\n" + odd_guidance
        if revision:
            prompt = (
                f"Revise existing PR #{revision['number']} at exact head "
                f"`{revision['head']['sha']}`. Read its current reviews, inline "
                "comments, discussion, and failing checks directly from GitHub. "
                "Address each current finding or explain with evidence why no code "
                "change is warranted. Push revisions to the existing branch; do not "
                "open another pull request. After responding, remove and reapply the "
                f"`{review_label}` label so the exact new head is reviewed. If no code "
                "change is needed, post that evidence on the PR before reapplying it.\n\n"
                + prompt
            )
        else:
            prompt += (
                f"\n\nAfter opening the pull request, add the `{review_label}` label so "
                "the independent reviewer checks its exact head."
            )
        return prompt

    def _submit(
        self, repository_id, issue, branch, base_branch, base_sha, *, revision=None
    ):
        revision_sha = revision["head"]["sha"] if revision else None
        key = revision_sha or issue.get("updated_at") or str(issue["number"])
        result = self.dispatcher.deliver(
            subject=f"{repository_id}:issue:{issue['number']}",
            delivery=f"{issue['number']}:{key}",
            prompt=self._prompt(
                issue,
                branch,
                base_branch,
                revision_sha or base_sha,
                revision=revision,
            ),
        )
        print(
            json.dumps(
                {
                    "repository": self.repository,
                    "issue": issue["number"],
                    "pr": revision["number"] if revision else None,
                    "disposition": result["disposition"],
                    "conversation_id": result["conversation_id"],
                }
            ),
            flush=True,
        )

    def _try_submit(
        self, repository_id, issue, branch, base_branch, base_sha, *, revision=None
    ):
        try:
            self._submit(
                repository_id,
                issue,
                branch,
                base_branch,
                base_sha,
                revision=revision,
            )
        except Exception as exc:  # noqa: BLE001 - one issue must not block the scan
            print(
                f"Failed to submit {self.repository} issue "
                f"#{issue.get('number', '?')}: {exc}",
                flush=True,
            )

    def run(self):
        trigger_label = self.config.get("trigger_label", workflow.TRIGGER_LABEL)
        branch_prefix = self.config.get("branch_prefix", workflow.BRANCH_PREFIX)
        issue_allowlist = self._configured_issue_numbers("issue_number_allowlist")
        planning_only = self._configured_issue_numbers(
            "planning_only_issue_numbers", []
        )
        repository = self.gh("GET", "")
        repository_id = repository["id"]
        base_branch = self.config.get("base_branch") or repository["default_branch"]
        base_sha = self.gh("GET", f"/git/ref/heads/{base_branch}")["object"]["sha"]
        issues = {issue["number"]: issue for issue in self.open_issues()}

        open_prs = self.gh_pages("/pulls?state=open")
        issue_prs = {}
        for pr in open_prs:
            match = re.fullmatch(
                re.escape(branch_prefix) + r"-(\d+)", pr["head"]["ref"]
            )
            if match:
                issue_number = int(match[1])
                if issue_allowlist is None or issue_number in issue_allowlist:
                    issue_prs[issue_number] = pr

        for issue_number, pr in sorted(issue_prs.items()):
            issue = issues.get(issue_number)
            if issue is None:
                continue
            if issue_number in planning_only:
                print(
                    json.dumps(
                        {
                            "repository": self.repository,
                            "issue": issue_number,
                            "disposition": "planning_only_guard_skipped_existing_pr",
                        }
                    ),
                    flush=True,
                )
                continue
            if self.statuses(pr["head"]["sha"]).get("software-factory/review") not in {
                "failure",
                "error",
            }:
                continue
            self._try_submit(
                repository_id,
                issue,
                pr["head"]["ref"],
                (pr.get("base") or {}).get("ref") or base_branch,
                base_sha,
                revision=pr,
            )

        ready = [
            issue
            for issue in issues.values()
            if issue["number"] not in issue_prs
            and (issue_allowlist is None or issue["number"] in issue_allowlist)
            and trigger_label in {label["name"] for label in issue.get("labels", [])}
            and self.dependencies_complete(issue)
        ]
        failed_issues = []
        for issue in sorted(
            ready,
            key=lambda item: (
                "priority:high"
                not in {label["name"] for label in item.get("labels", [])},
                item["number"],
            ),
        ):
            try:
                self._route_ready_issue(issue, repository_id, base_branch, base_sha)
            except Exception as exc:  # noqa: BLE001 - one Issue must not block the scan
                summary = safe_error_summary(exc, getattr(self, "token", None))
                failed_issues.append(
                    f"#{issue.get('number', '?')} ({type(exc).__name__}: {summary})"
                )
                print(
                    f"Failed to assess {self.repository} issue #{issue.get('number', '?')}: "
                    f"{summary}",
                    flush=True,
                )
        if failed_issues:
            raise RuntimeError(
                "Failed to process labelled issues: " + "; ".join(failed_issues)
            )


if __name__ == "__main__":
    with AgentConversationDispatcher() as dispatcher:
        run_repositories(IssueToPR, dispatcher=dispatcher)
