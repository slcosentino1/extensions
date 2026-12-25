import json
import sys
from unittest.mock import MagicMock
from urllib.error import HTTPError
from uuid import NAMESPACE_URL, UUID, uuid5

import agent_conversation
import github_client
import pytest
from openhands.sdk.skills import Skill
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.secret import LookupSecret


def _dispatcher(monkeypatch):
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    return agent_conversation.AgentConversationDispatcher()


def _restricted_launch_openapi():
    return {
        "components": {
            "schemas": {
                "AgentLaunchAdditions": {
                    "properties": {
                        "allowed_tool_types": {},
                        "allowed_skill_names": {},
                        "selected_llm_profile_ref": {},
                    }
                }
            }
        }
    }




class _DumpAgent:
    def __init__(self, data):
        self._data = data

    def model_dump(self, mode="json"):
        return self._data


def _server_get(openapi, tools=("glob", "grep", "read_only_file_editor")):
    def get(*args):
        path = args[-1]
        if path == "/openapi.json":
            return openapi
        if path == "/api/tools/":
            return list(tools)
        if path == "/api/server_info":
            return {"tools_version": "1.69.4"}
        if path.startswith("/api/conversations/"):
            raise HTTPError("url", 404, "Not Found", {}, None)
        raise AssertionError(f"unexpected GET {path}")
    return get


def _agent_payload(allowed, tool_names=(), skills=(), allowed_skills=()):
    return _DumpAgent(
        {
            "kind": "Agent",
            "allowed_tool_types": sorted(allowed),
            "tools": [{"name": name} for name in tool_names],
            "include_default_tools": sorted(
                name for name in allowed if name in {"FinishTool", "InvokeSkillTool"}
            ),
            "mcp_config": {},
            "agent_context": {
                "allowed_skill_names": sorted(allowed_skills),
                "skills": [{"name": name} for name in skills],
                "load_user_skills": False,
                "load_public_skills": False,
                "load_project_skills": False,
            },
        }
    )


def _state_key(subject):
    conversation_id = uuid5(NAMESPACE_URL, f"automation-1:{subject}")
    return f"agent-conversation-{conversation_id}"


def _fake_kv(monkeypatch, state):
    def request(key, method, value=None):
        if method == "GET":
            return state.get(key)
        state[key] = value
        return {"key": key, "value": value}

    monkeypatch.setattr(agent_conversation, "_kv_request", request)


def test_github_secret_falls_back_to_agent_server(monkeypatch):
    monkeypatch.delenv("REVIEW_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    secret = MagicMock()
    secret.get_value.return_value = "saved-token"
    workspace = MagicMock()
    workspace.get_secrets.return_value = {"REVIEW_TOKEN": secret}
    monkeypatch.setattr(
        "openhands.sdk.workspace.RemoteWorkspace", lambda **kwargs: workspace
    )

    assert github_client._load_secret("REVIEW_TOKEN") == "saved-token"
    workspace.get_secrets.assert_called_once_with(["REVIEW_TOKEN"])
    workspace.reset_client.assert_called_once_with()


def test_new_subject_uses_selected_profile_and_persists_mapping(monkeypatch, tmp_path):
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    scoped_secrets = {
        "GITHUB_TOKEN": LookupSecret(url="/api/settings/secrets/GITHUB_TOKEN")
    }
    workspace.get_secrets.return_value = scoped_secrets
    remote_workspace = MagicMock(return_value=workspace)
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", remote_workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    conversation = MagicMock()
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:7", "revision-1", "work")

    request = create.call_args.args[1]
    remote_workspace.assert_called_once_with(
        host="http://agent", api_key="session", working_dir=str(tmp_path)
    )
    assert request.workspace.working_dir == str(tmp_path)
    assert request.agent_profile_id == UUID("11111111-1111-4111-8111-111111111111")
    assert request.secrets == scoped_secrets
    workspace.get_secrets.assert_called_once_with(
        agent_profile_id="11111111-1111-4111-8111-111111111111"
    )
    assert request.initial_message.run is True
    assert result["disposition"] == "created"
    record = state[_state_key("repo:issue:7")]
    assert record == {
        "subject": "repo:issue:7",
        "conversation_id": result["conversation_id"],
        "delivery": "revision-1",
        # A caller with no revision identity records an empty head, which keeps
        # the dedupe keyed on `delivery` alone.
        "head": "",
    }


def test_new_subject_transports_explicit_llm_profile(monkeypatch, tmp_path):
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    create = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    contract = {
        "components": {
            "schemas": {
                "AgentLaunchAdditions": {
                    "properties": {"selected_llm_profile_ref": {}}
                }
            }
        }
    }
    verify = MagicMock(return_value=contract)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        verify,
    )

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.configure_selected_llm_profile_ref("fast")
        result = dispatcher.deliver("repo:issue:7", "revision-1", "work")

    request = create.call_args.args[1]
    assert request.agent_launch_additions.selected_llm_profile_ref == "fast"
    assert state[_state_key("repo:issue:7")] == {
        "subject": "repo:issue:7",
        "conversation_id": result["conversation_id"],
        "delivery": "revision-1",
        "head": "",
        "selected_llm_profile_ref": "fast",
    }
    verify.assert_called_once_with("/openapi.json")


def test_explicit_llm_profile_fails_before_create_without_server_support(
    monkeypatch, tmp_path
):
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    create = MagicMock()
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        lambda *_: {"components": {"schemas": {"AgentLaunchAdditions": {"properties": {}}}}},
    )

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.configure_selected_llm_profile_ref("fast")
        with pytest.raises(RuntimeError, match="missing: selected_llm_profile_ref"):
            dispatcher.deliver("repo:issue:7", "revision-1", "work")

    create.assert_not_called()
    assert state == {}


def test_changed_llm_profile_fails_before_resuming_a_conversation(monkeypatch):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
            "selected_llm_profile_ref": "fast",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    attach = MagicMock()
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.configure_selected_llm_profile_ref("slow")
        with pytest.raises(RuntimeError, match="differs from the existing conversation"):
            dispatcher.deliver("repo:pr:9", "head-2", "new")

    attach.assert_not_called()


def test_explicit_llm_profile_refuses_untracked_existing_conversation(monkeypatch):
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    conversation = MagicMock()
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.configure_selected_llm_profile_ref("fast")
        with pytest.raises(RuntimeError, match="Cannot verify the initial LLM profile"):
            dispatcher.deliver("repo:pr:9", "head-2", "new")

    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()
    conversation.close.assert_called_once_with()


def test_review_work_uses_configured_local_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    remote_workspace = MagicMock(return_value=workspace)
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", remote_workspace)
    conversation = MagicMock()
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(side_effect=missing),
    )
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.start_review_work(
            "22222222-2222-4222-8222-222222222222", "repo:pr:9", "review"
        )

    request = create.call_args.args[1]
    remote_workspace.assert_called_once_with(
        host="http://agent", api_key="session", working_dir=str(tmp_path)
    )
    assert request.workspace.working_dir == str(tmp_path)
    assert dispatcher.profile_is_explicit is True
    conversation.close.assert_called_once_with()


def test_restricted_review_work_carries_launch_policy_and_repository_workspace(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(side_effect=missing),
    )
    conversation = MagicMock()
    conversation.agent = _agent_payload(
        {"FinishTool", "GlobTool", "GrepTool", "InvokeSkillTool"},
        tool_names=("glob", "grep"),
        skills=("implementation-planning",),
        allowed_skills=("implementation-planning",),
    )
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    verify_contract = MagicMock(side_effect=_server_get(_restricted_launch_openapi()))
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        verify_contract,
    )

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.start_review_work(
            "22222222-2222-4222-8222-222222222222",
            "repo:issue:51:plan",
            "plan this issue",
            skills=[Skill(name="implementation-planning", content="# Plan")],
            system_message_suffix="read-only",
            allowed_tool_types=frozenset(
                {"FinishTool", "GlobTool", "GrepTool", "InvokeSkillTool"}
            ),
            allowed_skill_names=frozenset({"implementation-planning"}),
            max_iterations=24,
            workspace_path=str(tmp_path / "repo"),
            selected_llm_profile_ref="fast",
        )

    request = create.call_args.args[1]
    assert request.workspace.working_dir == str(tmp_path / "repo")
    assert request.max_iterations == 24
    assert request.agent_launch_additions.allowed_tool_types == [
        "FinishTool",
        "GlobTool",
        "GrepTool",
        "InvokeSkillTool",
    ]
    assert request.agent_launch_additions.allowed_skill_names == [
        "implementation-planning"
    ]
    assert request.agent_launch_additions.skills[0].name == "implementation-planning"
    assert request.agent_launch_additions.system_message_suffix_append == "read-only"
    assert request.agent_launch_additions.selected_llm_profile_ref == "fast"
    assert request.tool_module_qualnames == {
        "glob": "openhands.tools.glob.definition",
        "grep": "openhands.tools.grep.definition",
    }
    calls = [call.args[0] for call in verify_contract.call_args_list]
    assert "/openapi.json" in calls and "/api/tools/" in calls
    conversation.run.assert_called_once_with(blocking=False)
    conversation.close.assert_called_once_with()


def test_task_understanding_allowlist_does_not_load_planning_tool_modules(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(side_effect=missing),
    )
    conversation = MagicMock()
    conversation.agent = _agent_payload(
        {"FinishTool", "InvokeSkillTool"},
        tool_names=(),
        skills=("task-understanding",),
        allowed_skills=("task-understanding",),
    )
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        _server_get(_restricted_launch_openapi()),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.start_review_work(
            "22222222-2222-4222-8222-222222222223",
            "repo:issue:51:assessment",
            "assess this issue",
            skills=[Skill(name="task-understanding", content="# Understand")],
            allowed_tool_types=frozenset({"FinishTool", "InvokeSkillTool"}),
            allowed_skill_names=frozenset({"task-understanding"}),
        )

    request = create.call_args.args[1]
    assert request.tool_module_qualnames == {}
    assert request.agent_launch_additions.allowed_tool_types == [
        "FinishTool",
        "InvokeSkillTool",
    ]
    assert request.agent_launch_additions.allowed_skill_names == ["task-understanding"]


def test_restricted_review_work_fails_closed_when_server_contract_lacks_allowlists(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing", request=MagicMock(), response=MagicMock(status_code=404)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    create = MagicMock()
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        lambda *_: {"components": {"schemas": {"AgentLaunchAdditions": {"properties": {}}}}},
    )

    with _dispatcher(monkeypatch) as dispatcher:
        with pytest.raises(RuntimeError, match="cannot enforce restricted launches"):
            dispatcher.start_review_work(
                "22222222-2222-4222-8222-222222222222",
                "repo:issue:51:plan",
                "plan this issue",
                skills=[Skill(name="implementation-planning", content="# Plan")],
                allowed_tool_types=frozenset({"GrepTool"}),
                allowed_skill_names=frozenset({"implementation-planning"}),
                workspace_path=str(tmp_path / "repo"),
            )

    create.assert_not_called()


def test_restricted_review_work_reuses_existing_conversation(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    existing = MagicMock()
    attach = MagicMock(return_value=existing)
    create = MagicMock()
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.start_review_work(
            "22222222-2222-4222-8222-222222222222", "subject", "prompt"
        )

    create.assert_not_called()
    existing.close.assert_called_once_with()


def test_known_subject_resumes_once_per_delivery(monkeypatch):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    scoped_secrets = {
        "GITHUB_TOKEN": LookupSecret(url="/api/settings/secrets/GITHUB_TOKEN")
    }
    workspace.get_secrets.return_value = scoped_secrets
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.FINISHED
    attach = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)
    with _dispatcher(monkeypatch) as dispatcher:
        duplicate = dispatcher.deliver("repo:pr:9", "head-1", "old")
        resumed = dispatcher.deliver("repo:pr:9", "head-2", "new")

    assert duplicate["disposition"] == "deduplicated"
    assert resumed["disposition"] == "resumed"
    conversation.update_secrets.assert_called_once_with(scoped_secrets)
    conversation.send_message.assert_called_once_with("new")
    conversation.run.assert_called_once_with(blocking=False)


@pytest.mark.parametrize(
    ("status", "disposition", "should_run"),
    [
        (ConversationExecutionStatus.IDLE, "resumed", True),
        (ConversationExecutionStatus.PAUSED, "resumed", True),
        (ConversationExecutionStatus.RUNNING, "in_progress", False),
    ],
)
def test_same_delivery_resumes_only_inactive_conversation(
    monkeypatch, status, disposition, should_run
):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = status
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == disposition
    conversation.send_message.assert_not_called()
    conversation.update_secrets.assert_called_once_with(dispatcher._secrets)
    if should_run:
        conversation.run.assert_called_once_with(blocking=False)
    else:
        conversation.run.assert_not_called()


def test_new_delivery_on_a_running_same_head_is_not_a_second_review(monkeypatch):
    """A fresh trigger for a head already under review must not start a review.

    This is the duplicate the trigger-keyed delivery alone allowed: a second
    review request (or a label re-applied after the bot's own handoff) produces a
    new delivery key, which would send a new turn and publish a second review of
    the head an in-flight conversation is already reviewing.
    """
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "42:head-2",
            "head": "head-2",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.RUNNING
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "43:head-2", "again", head="head-2")

    assert result["disposition"] == "in_progress"
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()
    # The revision the live turn is working on is left recorded, not overwritten
    # by the trigger that arrived beside it.
    assert state[_state_key("repo:pr:9")]["delivery"] == "42:head-2"


def test_new_delivery_on_a_running_new_head_still_sends_a_turn(monkeypatch):
    """A moved head is new work, so the running conversation gets the new turn."""
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "42:head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.RUNNING
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "43:head-2", "next", head="head-2")

    assert result["disposition"] == "resumed"
    conversation.send_message.assert_called_once_with("next")
    conversation.run.assert_called_once_with(blocking=False)
    assert state[_state_key("repo:pr:9")] == {
        "subject": "repo:pr:9",
        "conversation_id": result["conversation_id"],
        "delivery": "43:head-2",
        "head": "head-2",
    }


def _errored_local_conversation(monkeypatch):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.ERROR
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )
    return conversation


def test_errored_conversation_retries_its_delivery(monkeypatch):
    """A matched delivery whose conversation died is retried, not deduplicated.

    The delivery string never changes for a stable subject, so treating ERROR as
    "deduplicated" would strand that subject forever with its work unfinished.
    """
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == "retried"
    conversation.update_secrets.assert_called_once_with(dispatcher._secrets)
    conversation.send_message.assert_called_once_with("old")
    conversation.run.assert_called_once_with(blocking=False)
    assert state[_state_key("repo:pr:9")]["error_retries"] == 1


def test_errored_conversation_stops_retrying_after_the_bound(monkeypatch):
    """A conversation that keeps failing is not re-run on every scan."""
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == "deduplicated"
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()


def test_new_delivery_resets_the_error_retry_count(monkeypatch):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-2", "new")

    assert result["disposition"] == "resumed"
    conversation.send_message.assert_called_once_with("new")
    assert "error_retries" not in state[_state_key("repo:pr:9")]


def test_subjects_use_independent_kv_records(monkeypatch):
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "create",
        MagicMock(side_effect=[MagicMock(), MagicMock()]),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.deliver("repo:issue:7", "revision-1", "first")
        dispatcher.deliver("repo:issue:8", "revision-1", "second")

    assert set(state) == {
        _state_key("repo:issue:7"),
        _state_key("repo:issue:8"),
    }


# --- OpenHands Cloud and Enterprise: conversations go through the OpenHands API


class _FakeCloud:
    """The OpenHands API's conversations, as the dispatcher uses them."""

    def __init__(self, conversation=None, agent_profiles=None):
        self.conversation = conversation
        self.profiles = agent_profiles
        self.started = []
        self.sent = []

    def get(self, conversation_id):
        return self.conversation

    def start(self, conversation_id, profile_id, title, prompt, selected_llm_profile_ref=None):
        self.started.append(
            {
                "id": str(conversation_id),
                "profile": str(profile_id),
                "prompt": prompt,
                "llm_profile": selected_llm_profile_ref,
            }
        )

    def validate_llm_profile(self, selected_ref, profile_id):
        self.validated = (selected_ref, profile_id)
        return str(profile_id or "11111111-1111-4111-8111-111111111111")

    def agent_profiles(self):
        if self.profiles is None:
            raise HTTPError("/api/agent-profiles", 403, "forbidden", {}, None)
        return self.profiles

    def send(self, conversation, prompt):
        self.sent.append(prompt)

    def run(self, conversation):
        pass


def _cloud_dispatcher(
    monkeypatch,
    cloud,
    profile_id="11111111-1111-4111-8111-111111111111",
):
    monkeypatch.delenv("AGENT_SERVER_URL", raising=False)
    monkeypatch.setenv("SESSION_API_KEY", "session")
    if profile_id is None:
        monkeypatch.delenv("AUTOMATION_AGENT_PROFILE_ID", raising=False)
    else:
        monkeypatch.setenv("AUTOMATION_AGENT_PROFILE_ID", profile_id)
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    monkeypatch.setattr(agent_conversation, "CloudConversations", lambda: cloud)
    return agent_conversation.AgentConversationDispatcher()


def test_cloud_run_starts_a_new_subject_with_the_selected_profile(monkeypatch):
    # Arrange
    state = {}
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud()

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it")

    # Assert
    assert result["disposition"] == "created"
    [started] = cloud.started
    assert started["profile"] == "11111111-1111-4111-8111-111111111111"
    assert state[_state_key("repo:pr:7")]["conversation_id"] == started["id"]


def test_cloud_run_transports_explicit_llm_profile_without_shared_profile_mutation(
    monkeypatch,
):
    state = {}
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud()

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        dispatcher.configure_selected_llm_profile_ref("fast")
        result = dispatcher.deliver("repo:pr:8", "head-1", "review it")

    [started] = cloud.started
    assert cloud.validated == (
        "fast",
        agent_conversation.UUID("11111111-1111-4111-8111-111111111111"),
    )
    assert started["llm_profile"] == "fast"
    assert state[_state_key("repo:pr:8")]["selected_llm_profile_ref"] == "fast"
    assert result["disposition"] == "created"


def test_cloud_pins_active_agent_profile_when_selection_is_explicit(monkeypatch):
    state = {}
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud()
    with _cloud_dispatcher(monkeypatch, cloud, profile_id=None) as dispatcher:
        dispatcher.configure_selected_llm_profile_ref("fast")
        dispatcher.deliver("repo:pr:10", "head-1", "review it")

    [started] = cloud.started
    assert started["profile"] == "11111111-1111-4111-8111-111111111111"
    assert dispatcher.profile_id == agent_conversation.UUID(started["profile"])


def test_cloud_start_uses_native_llm_profile_field_and_checks_profile_scope(
    monkeypatch,
):
    monkeypatch.setenv("OPENHANDS_CLOUD_API_URL", "https://cloud.example")
    monkeypatch.setenv("OPENHANDS_API_KEY", "test-key")
    cloud = agent_conversation.CloudConversations()
    calls = []

    def request(method, url, body=None, headers=None):
        calls.append((method, url, body))
        if url == "/api/agent-profiles":
            return {
                "active_agent_profile_id": "agent-1",
                "profiles": [{"id": "agent-1", "name": "reviewer"}],
            }
        if url == "/api/agent-profiles/reviewer":
            return {
                "profile": {
                    "agent_kind": "openhands",
                    "llm_profile_ref": "fast",
                    "available_llm_profile_refs": ["fast", "smart"],
                }
            }
        if url == "/api/profiles":
            return {
                "profiles": [
                    {"name": "fast"},
                    {"name": "smart"},
                    {"name": "other"},
                ]
            }
        return {}

    monkeypatch.setattr(cloud, "_request", request)
    assert cloud.validate_llm_profile("smart", None) == "agent-1"
    with pytest.raises(ValueError, match="not allowed"):
        cloud.validate_llm_profile("other", None)

    cloud.start(
        "22222222-2222-4222-8222-222222222222",
        "agent-1",
        "subject",
        "review",
        "smart",
    )
    [(_, url, body)] = [call for call in calls if call[0] == "POST"]
    assert url == "/api/v1/app-conversations"
    assert body["agent_profile_id"] == "agent-1"
    assert body["llm_profile"] == "smart"
    assert "agent_launch_additions" not in body


def test_run_repositories_configures_dispatcher_from_worker_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    (tmp_path / "config.json").write_text(
        json.dumps({"repos": [], "selected_llm_profile_ref": "fast"})
    )
    dispatcher = MagicMock()

    class NoRepositories:
        @staticmethod
        def repository_configurations(config):
            return []

    assert github_client.run_repositories(
        NoRepositories, dispatcher=dispatcher
    ) is None
    dispatcher.configure_selected_llm_profile_ref.assert_called_once_with("fast")


def test_cloud_planning_fails_closed_when_restrictions_are_requested(monkeypatch):
    cloud = _FakeCloud()
    dispatcher = _cloud_dispatcher(monkeypatch, cloud)

    with pytest.raises(RuntimeError, match="cannot enforce per-conversation"):
        dispatcher.start_review_work(
            "22222222-2222-4222-8222-222222222222",
            "repo:issue:51:plan",
            "plan the issue",
            skills=[Skill(name="implementation-planning", content="# Plan")],
            allowed_tool_types=frozenset({"GrepTool"}),
            allowed_skill_names=frozenset({"implementation-planning"}),
            workspace_path="/workspace/repo",
        )

    assert cloud.started == []


def test_cloud_run_does_not_start_a_second_conversation_while_one_is_starting(
    monkeypatch,
):
    # Arrange - the first delivery's conversation is not listed by the API yet
    state = {}
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud()
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")
        recorded = dict(state[_state_key("repo:pr:7")])

        # Act - a new revision arrives before it is
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert - nothing is started, and the record is left for the next trigger
    assert result["disposition"] == "in_progress"
    assert len(cloud.started) == 1
    assert state[_state_key("repo:pr:7")] == recorded


def test_cloud_run_sends_a_new_revision_to_the_subjects_conversation(monkeypatch):
    # Arrange
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "idle"})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert
    assert result["disposition"] == "resumed"
    assert cloud.sent == ["review again"]
    assert cloud.started == []


def test_cloud_run_replaces_a_conversation_whose_sandbox_is_gone(monkeypatch):
    # Arrange
    gone = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": gone,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "MISSING", "execution_status": None})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert - the API does not start an id twice, so the subject gets a new one
    assert result["disposition"] == "created"
    [started] = cloud.started
    assert started["id"] != gone
    assert state[_state_key("repo:pr:7")]["conversation_id"] == started["id"]


def test_cloud_run_retries_a_delivery_whose_conversation_errored(monkeypatch):
    # Arrange
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "error"})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")

    # Assert
    assert result["disposition"] == "retried"
    assert cloud.sent == ["review it"]
    assert cloud.started == []
    assert state[_state_key("repo:pr:7")]["error_retries"] == 1


def test_cloud_run_stops_retrying_an_errored_delivery_after_the_bound(monkeypatch):
    # Arrange
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "error"})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")

    # Assert
    assert result["disposition"] == "deduplicated"
    assert cloud.sent == []


def test_cloud_prompt_names_the_replacement_conversation(monkeypatch):
    """A prompt that names its conversation names the one actually started."""
    gone = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": gone,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "MISSING", "execution_status": None})

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7",
            "revision-2",
            lambda conversation_id: f"review as {conversation_id}",
            head="sha-2",
        )

    [started] = cloud.started
    assert started["prompt"] == f"review as {result['conversation_id']}"
    assert result["conversation_id"] != gone


def test_cloud_llm_provenance_reads_the_conversation_and_its_launch_profile(
    monkeypatch,
):
    launched = {
        "agent_profile_id": "11111111-1111-4111-8111-111111111111",
        "revision": 2,
    }
    profile = {
        "id": launched["agent_profile_id"],
        "name": "Code reviewer",
        "revision": 2,
        "llm_profile_ref": "review-sonnet",
    }
    conversation = {
        "llm_model": "anthropic/claude-sonnet-4-5",
        "launched_agent_profile": launched,
    }

    current = _cloud_dispatcher(monkeypatch, _FakeCloud(conversation, [profile]))
    edited = _cloud_dispatcher(
        monkeypatch, _FakeCloud(conversation, [{**profile, "revision": 3}])
    )
    unreadable = _cloud_dispatcher(monkeypatch, _FakeCloud(conversation, None))
    gone = _cloud_dispatcher(monkeypatch, _FakeCloud(None, [profile]))

    assert current.llm_provenance("conversation") == (
        "review-sonnet",
        "anthropic/claude-sonnet-4-5",
    )
    assert current.llm_provenance(
        "conversation", selected_llm_profile_ref="one-off-review"
    ) == ("one-off-review", "anthropic/claude-sonnet-4-5")
    # An agent profile edited since launch, or one that cannot be read, cannot
    # name the LLM profile the conversation started with; its model is known.
    assert edited.llm_provenance("conversation") == (
        "unknown",
        "anthropic/claude-sonnet-4-5",
    )
    assert unreadable.llm_provenance("conversation") == (
        "unknown",
        "anthropic/claude-sonnet-4-5",
    )
    assert gone.llm_provenance("conversation") is None


def test_subject_conversation_is_this_automations_recorded_conversation(monkeypatch):
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
        }
    }
    _fake_kv(monkeypatch, state)
    dispatcher = _dispatcher(monkeypatch)

    assert (
        dispatcher.subject_conversation("repo:pr:7")
        == "22222222-2222-4222-8222-222222222222"
    )
    assert dispatcher.subject_conversation("repo:pr:8") is None


def test_subject_selected_profile_requires_matching_saved_conversation(monkeypatch):
    conversation_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": conversation_id,
            "selected_llm_profile_ref": "one-off-review",
        }
    }
    _fake_kv(monkeypatch, state)
    dispatcher = _dispatcher(monkeypatch)

    assert dispatcher.subject_selected_llm_profile_ref(
        "repo:pr:7", conversation_id
    ) == "one-off-review"
    with pytest.raises(RuntimeError, match="Cannot verify the initial LLM profile"):
        dispatcher.subject_selected_llm_profile_ref("repo:pr:7", "other-conversation")


@pytest.mark.parametrize("status", [404, 500])
def test_local_llm_provenance_of_a_missing_conversation(monkeypatch, status):
    def urlopen(request, timeout):
        assert request.full_url.endswith("/api/conversations/conversation")
        assert request.get_header("X-session-api-key") == "session"
        raise HTTPError(request.full_url, status, "error", {}, None)

    monkeypatch.setattr(agent_conversation, "urlopen", urlopen)
    dispatcher = _dispatcher(monkeypatch)

    if status == 404:
        # A deleted conversation names no LLM, so nothing is attributed to it.
        assert dispatcher.llm_provenance("conversation") is None
    else:
        with pytest.raises(HTTPError):
            dispatcher.llm_provenance("conversation")


def test_cloud_error_retry_renders_the_prompt_for_its_conversation(monkeypatch):
    """A retried delivery still names the conversation it is sent to."""
    current = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": current,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "error"})

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7",
            "revision-1",
            lambda conversation_id: f"review as {conversation_id}",
            head="sha-1",
        )

    assert result["disposition"] == "retried"
    assert cloud.sent == [f"review as {current}"]


def _reviewer_server_get(openapi, *, tools=("read_only_file_editor",), version="1.69.4", conversations=None):
    conversations = {} if conversations is None else conversations

    def get(*args):
        path = args[-1]
        if path == "/openapi.json":
            return openapi
        if path == "/api/tools/":
            return list(tools)
        if path == "/api/server_info":
            return {"tools_version": version}
        if path.startswith("/api/conversations/"):
            cid = path.rsplit("/", 1)[-1]
            if cid in conversations:
                return conversations[cid]
            raise HTTPError("url", 404, "Not Found", {}, None)
        raise AssertionError(f"unexpected GET {path}")

    return get


def _reviewer_agent_payload():
    return _agent_payload(
        {"FinishTool", "ReadOnlyFileEditorTool"},
        tool_names=("read_only_file_editor",),
        skills=(),
        allowed_skills=(),
    )


def _reviewer_conversation_info(agent=None):
    return {
        "id": "22222222-2222-4222-8222-222222222222",
        "agent": (agent or _reviewer_agent_payload()).model_dump(mode="json"),
        "client_tools": [],
    }


def test_verify_reviewer_runtime_requires_tool_and_new_tools_version(monkeypatch):
    openapi = _restricted_launch_openapi()
    dispatcher = _dispatcher(monkeypatch)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        _reviewer_server_get(openapi),
    )
    dispatcher.verify_reviewer_runtime()

    missing = _dispatcher(monkeypatch)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        _reviewer_server_get(openapi, tools=()),
    )
    with pytest.raises(RuntimeError, match="missing required restricted tools"):
        missing.verify_reviewer_runtime()

    stale = _dispatcher(monkeypatch)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        _reviewer_server_get(openapi, version="1.69.3"),
    )
    with pytest.raises(RuntimeError, match="openhands-tools >= 1.69.4"):
        stale.verify_reviewer_runtime()


def test_verify_reviewer_runtime_rejects_non_empty_skill_allowlist(monkeypatch):
    openapi = _restricted_launch_openapi()
    openapi["components"]["schemas"]["AgentLaunchAdditions"]["properties"][
        "allowed_skill_names"
    ] = {"type": "array", "minItems": 1}
    dispatcher = _dispatcher(monkeypatch)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        _reviewer_server_get(openapi),
    )
    with pytest.raises(RuntimeError, match="empty Skill allowlist"):
        dispatcher.verify_reviewer_runtime()


def test_restricted_review_work_rejects_launched_agent_with_extra_tool(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    conversation = MagicMock()
    conversation.agent = _DumpAgent(
        {
            **_reviewer_agent_payload().model_dump(mode="json"),
            "tools": [{"name": "read_only_file_editor"}, {"name": "terminal"}],
        }
    )
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        _reviewer_server_get(_restricted_launch_openapi()),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        with pytest.raises(RuntimeError, match="unauthorized tools"):
            dispatcher.start_review_work(
                "22222222-2222-4222-8222-222222222222",
                "repo:pr:1",
                "review",
                allowed_tool_types=frozenset({"FinishTool", "ReadOnlyFileEditorTool"}),
                allowed_skill_names=frozenset(),
                workspace_path=str(tmp_path / "repo"),
                conversation_secrets={},
            )

    conversation.run.assert_not_called()
    conversation.close.assert_called_once_with()


def test_restricted_review_work_creates_fresh_conversation_for_unrestricted_existing(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    old_id = "22222222-2222-4222-8222-222222222222"
    broad = _DumpAgent(
        {
            "kind": "Agent",
            "allowed_tool_types": ["TerminalTool", "FileEditorTool"],
            "tools": [{"name": "terminal"}, {"name": "file_editor"}],
            "include_default_tools": ["FinishTool"],
            "mcp_config": {"server": {"command": "x"}},
            "agent_context": {"allowed_skill_names": None, "skills": []},
        }
    )
    existing = {"id": old_id, "agent": broad.model_dump(mode="json"), "client_tools": []}
    conversation = MagicMock()
    conversation.agent = _reviewer_agent_payload()
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)
    attach = MagicMock()
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        _reviewer_server_get(
            _restricted_launch_openapi(), conversations={old_id: existing}
        ),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.start_review_work(
            old_id,
            "repo:pr:1",
            "review",
            allowed_tool_types=frozenset({"FinishTool", "ReadOnlyFileEditorTool"}),
            allowed_skill_names=frozenset(),
            workspace_path=str(tmp_path / "repo"),
            conversation_secrets={},
        )

    attach.assert_not_called()
    request = create.call_args.args[1]
    assert str(request.conversation_id) != old_id
    assert result == str(request.conversation_id)
    assert request.secrets == {}
    assert request.agent_launch_additions.allowed_tool_types == [
        "FinishTool",
        "ReadOnlyFileEditorTool",
    ]
    assert request.agent_launch_additions.allowed_skill_names == []
    assert request.initial_message.run is False
    conversation.run.assert_called_once_with(blocking=False)


def test_restricted_review_work_reuses_verified_restricted_existing(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)
    old_id = "22222222-2222-4222-8222-222222222222"
    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        _reviewer_server_get(
            _restricted_launch_openapi(),
            conversations={old_id: _reviewer_conversation_info()},
        ),
    )
    create = MagicMock()
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.start_review_work(
            old_id,
            "repo:pr:1",
            "review",
            allowed_tool_types=frozenset({"FinishTool", "ReadOnlyFileEditorTool"}),
            allowed_skill_names=frozenset(),
            workspace_path=str(tmp_path / "repo"),
            conversation_secrets={},
        )

    assert result == old_id
    create.assert_not_called()


def test_restricted_review_work_fails_closed_on_unverifiable_existing(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", lambda **_: workspace)

    def failing_get(*args):
        path = args[-1]
        if path == "/openapi.json":
            return _restricted_launch_openapi()
        if path == "/api/tools/":
            return ["read_only_file_editor"]
        if path == "/api/server_info":
            return {"tools_version": "1.69.4"}
        raise RuntimeError("metadata unavailable")

    monkeypatch.setattr(
        agent_conversation.AgentConversationDispatcher,
        "_agent_server_get",
        failing_get,
    )
    create = MagicMock()
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        with pytest.raises(RuntimeError, match="Cannot verify the existing conversation"):
            dispatcher.start_review_work(
                "22222222-2222-4222-8222-222222222222",
                "repo:pr:1",
                "review",
                allowed_tool_types=frozenset(
                    {"FinishTool", "ReadOnlyFileEditorTool"}
                ),
                allowed_skill_names=frozenset(),
                workspace_path=str(tmp_path / "repo"),
                conversation_secrets={},
            )

    create.assert_not_called()
