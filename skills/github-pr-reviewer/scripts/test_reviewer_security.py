from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent))
import main


def test_reviewer_agent_has_only_the_read_only_file_tool(monkeypatch):
    monkeypatch.setattr(
        main,
        "_fetch_settings",
        lambda *_: {"agent_settings": {"llm": {"model": "test-model"}}},
    )

    agent = main._get_agent_dict("http://agent", "key")

    assert agent["tools"] == [{"name": "ReadOnlyFileEditorTool"}]


def test_reviewer_launch_contract_requires_empty_skill_allowlist(monkeypatch):
    monkeypatch.setattr(
        main,
        "_oh_request",
        lambda *_args, **_kwargs: {
            "components": {
                "schemas": {
                    "AgentLaunchAdditions": {
                        "properties": {
                            "allowed_tool_types": {"type": "array"},
                            "allowed_skill_names": {"type": "array", "minItems": 1},
                        }
                    }
                }
            }
        },
    )

    try:
        main._verify_reviewer_launch_contract("http://agent", "key")
    except RuntimeError as exc:
        assert "empty Skill allowlist" in str(exc)
    else:
        raise AssertionError("an Agent Server requiring a non-empty Skill allowlist must fail closed")


def test_create_conversation_sends_restricted_launch_without_mcp(tmp_path, monkeypatch):
    captured = {}

    monkeypatch.setattr(main, "_verify_reviewer_launch_contract", lambda *_: None)
    monkeypatch.setattr(main, "_build_secrets_payload", lambda *_: {})
    def request(_url, _key, method, path, payload=None):
        captured.update(method=method, path=path, payload=payload)
        return {"id": "conversation-id"}

    monkeypatch.setattr(main, "_oh_request", request)

    conversation_id = main.create_conversation(
        "http://agent",
        "key",
        "review this checkout",
        tmp_path,
        agent={"kind": "Agent", "llm": {"model": "test"}, "tools": [{"name": "ReadOnlyFileEditorTool"}]},
        conversation_id="conversation-id",
    )

    assert conversation_id == "conversation-id"
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/conversations"
    assert captured["payload"]["agent_launch_additions"] == {
        "allowed_tool_types": ["FinishTool", "ReadOnlyFileEditorTool"],
        "allowed_skill_names": [],
    }
    assert "mcp_config" not in captured["payload"]
    assert captured["payload"]["workspace"]["working_dir"] == str(tmp_path.resolve())
