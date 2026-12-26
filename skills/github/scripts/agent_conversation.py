"""Idempotently deliver automation work to profile-backed conversations."""

import base64
import json
import os
import posixpath
import time
from collections.abc import Callable
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

try:
    import httpx
    from openhands.sdk import RemoteConversation
    from openhands.sdk.conversation.request import (
        AgentLaunchAdditions,
        SendMessageRequest,
        StartConversationRequest,
    )
    from openhands.sdk.conversation.state import ConversationExecutionStatus
    from openhands.sdk.llm.message import TextContent
    from openhands.sdk.workspace import LocalWorkspace, RemoteWorkspace
except ImportError:
    # A run on OpenHands Cloud or Enterprise has no SDK on its Python path and
    # does not need one: CloudConversations speaks the OpenHands API instead.
    httpx = RemoteConversation = SendMessageRequest = None
    StartConversationRequest = ConversationExecutionStatus = None
    AgentLaunchAdditions = None
    TextContent = LocalWorkspace = RemoteWorkspace = None

_CONVERSATION_KEY_PREFIX = "agent-conversation-"

# How long a conversation the OpenHands API was asked to start may take to
# appear before the start is taken to have failed and is made again.
_CLOUD_START_GRACE_SECONDS = 10 * 60
# How long to wait for a paused conversation's sandbox to come back up.
_CLOUD_RESUME_TIMEOUT_SECONDS = 120
_CLOUD_POLL_SECONDS = 3
# How many times a matched delivery whose conversation ended in ERROR is sent
# again. The delivery key never changes for a stable subject, so without a
# retry its work is stranded; without a bound, a conversation that fails the
# same way every time would be re-run on every scan.
_MAX_ERROR_RETRIES = 2

# Tool modules are loaded by the Agent Server for each conversation. Keep this
# launch registry limited to read-only inspection tools.
_RESTRICTED_TOOL_MODULES = {
    "GlobTool": ("openhands.tools.glob", "GlobTool"),
    "GrepTool": ("openhands.tools.grep", "GrepTool"),
    "ReadOnlyFileEditorTool": (
        "openhands.tools.file_editor.readonly",
        "ReadOnlyFileEditorTool",
    ),
}
_RESTRICTED_TOOL_SPEC_NAMES = {
    "GlobTool": "glob",
    "GrepTool": "grep",
    "ReadOnlyFileEditorTool": "read_only_file_editor",
}
_BUILTIN_TOOL_TYPES = frozenset(
    {
        "FinishTool",
        "ThinkTool",
        "InvokeSkillTool",
        "SwitchLLMTool",
        "VisionInspectTool",
        "ClassifyAndSwitchLLMTool",
    }
)
REVIEWER_ALLOWED_TOOL_TYPES = ("FinishTool", "ReadOnlyFileEditorTool")
REVIEWER_MIN_TOOLS_VERSION = "1.69.4"


def _version_tuple(value: str) -> tuple[int, ...]:
    parts = []
    for item in value.split("."):
        digits = "".join(ch for ch in item if ch.isdigit())
        if not digits:
            raise ValueError("invalid version")
        parts.append(int(digits))
    return tuple(parts)


def _register_tools() -> None:
    """Register tool models needed to deserialize an attached agent."""
    from openhands.tools import register_default_tools

    register_default_tools()


def _kv_request(key: str, method: str, value: dict | None = None) -> dict | None:
    base_url = os.environ.get("AUTOMATION_API_URL", "").rstrip("/")
    token = os.environ.get("AUTOMATION_KV_TOKEN", "")
    if not base_url or not token:
        raise RuntimeError("Automation KV is required for agent conversation dispatch")
    request = Request(
        f"{base_url}/v1/kv/{key}",
        data=json.dumps(value).encode() if value is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urlopen(request, timeout=90) as response:
            body = json.load(response)
    except HTTPError as exc:
        if method == "GET" and exc.code == 404:
            return None
        raise
    return body.get("value") if method == "GET" else body


class CloudConversations:
    """The conversations of a run on OpenHands Cloud or Enterprise.

    Such a run has no Agent Server to attach to. The OpenHands API starts each
    conversation in a sandbox of its own, which outlives the run's, with the
    agent profile's model, tools and secrets resolved on the server.
    """

    def __init__(self) -> None:
        self.api = os.environ["OPENHANDS_CLOUD_API_URL"].rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {os.environ['OPENHANDS_API_KEY']}",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, url: str, body=None, headers=None):
        request = Request(
            url if url.startswith("http") else f"{self.api}{url}",
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers or self.headers,
            method=method,
        )
        with urlopen(request, timeout=90) as response:
            raw = response.read()
        return json.loads(raw) if raw.strip() else {}

    def get(self, conversation_id) -> dict | None:
        """The conversation, or None while the API has no record of it."""
        found = self._request("GET", f"/api/v1/app-conversations?ids={conversation_id}")
        return found[0] if found else None

    def start(
        self,
        conversation_id,
        profile_id,
        title: str,
        prompt: str,
        selected_llm_profile_ref: str | None = None,
    ) -> None:
        body = {
            "conversation_id": str(conversation_id),
            "title": title,
            "initial_message": _user_message(prompt),
        }
        if profile_id is not None:
            # Without one the API launches the member's active profile, or the
            # default settings when none is active.
            body["agent_profile_id"] = str(profile_id)
        if selected_llm_profile_ref is not None:
            # Cloud's public AppConversationStartRequest accepts `llm_profile`
            # as a one-off saved-profile override, alongside agent_profile_id.
            # It does not accept SDK AgentLaunchAdditions on this endpoint.
            body["llm_profile"] = selected_llm_profile_ref
        self._request("POST", "/api/v1/app-conversations", body)

    def agent_profiles(self) -> list[dict]:
        listing = self._request("GET", "/api/agent-profiles")
        return (listing or {}).get("profiles") or []

    def validate_llm_profile(self, selected_ref: str, profile_id) -> str:
        """Verify the launch profile allows the selection and return its stable id."""
        listing = self._request("GET", "/api/agent-profiles") or {}
        profiles = listing.get("profiles") or []
        active_id = listing.get("active_agent_profile_id")
        expected_id = str(profile_id) if profile_id is not None else active_id
        profile = next(
            (item for item in profiles if str(item.get("id")) == str(expected_id)),
            None,
        )
        if profile is None:
            raise RuntimeError(
                "Cannot verify the selected LLM profile against the active Agent Profile"
            )
        name = profile.get("name")
        if not isinstance(name, str) or not name:
            raise RuntimeError("Cloud did not return the Agent Profile name")
        detail = self._request(
            "GET", f"/api/agent-profiles/{quote(name, safe='')}"
        ) or {}
        agent = detail.get("profile") or detail
        if agent.get("agent_kind") != "openhands":
            raise ValueError("LLM profile selection requires an OpenHands Agent Profile")

        available = agent.get("available_llm_profile_refs")
        default_ref = agent.get("llm_profile_ref")
        if available == "all":
            return str(profile["id"])
        allowed = set(available) if isinstance(available, list) else set()
        if isinstance(default_ref, str) and default_ref:
            allowed.add(default_ref)
        if selected_ref not in allowed:
            raise ValueError(
                "Selected LLM profile is not allowed by the active Agent Profile"
            )
        return str(profile["id"])
        # The Cloud start endpoint resolves the named saved profile as part of
        # POST /api/v1/app-conversations and returns an error before a start
        # task is created when the profile does not exist. Do not use the
        # unrelated local /api/profiles route here: Cloud profile stores may be
        # organization-scoped and are served from a different endpoint.

    def run(self, conversation: dict) -> None:
        """Start the next turn of an idle conversation on its own Agent Server."""
        try:
            self._request(
                "POST",
                f"{conversation['conversation_url']}/run",
                headers={"X-Session-API-Key": conversation["session_api_key"]},
            )
        except HTTPError as exc:
            if exc.code != 409:  # 409: a turn is already running
                raise

    def send(self, conversation: dict, prompt: str) -> None:
        """Send the next turn, waking the conversation's sandbox if it is paused."""
        conversation_id = conversation["id"]
        if conversation.get("sandbox_status") != "RUNNING":
            self._request(
                "POST", f"/api/v1/sandboxes/{conversation['sandbox_id']}/resume"
            )
            deadline = time.monotonic() + _CLOUD_RESUME_TIMEOUT_SECONDS
            # The execution status is only reported once the sandbox's Agent
            # Server answers, which is when it can take the message.
            while not (self.get(conversation_id) or {}).get("execution_status"):
                if time.monotonic() > deadline:
                    raise RuntimeError(
                        f"Conversation {conversation_id} did not resume in time"
                    )
                time.sleep(_CLOUD_POLL_SECONDS)
        self._request(
            "POST",
            f"/api/v1/app-conversations/{conversation_id}/send-message",
            {**_user_message(prompt), "run": True},
        )


def _user_message(text: str) -> dict:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def _render(prompt, conversation_id) -> str:
    """The text of `prompt` for the conversation it is delivered to.

    A caller that must name the receiving conversation in its own prompt (a
    marker the deterministic side later looks for, say) passes a function of
    the conversation id, because only delivery decides which conversation that
    is.
    """
    return prompt(str(conversation_id)) if callable(prompt) else prompt


class AgentConversationDispatcher:
    """Deliver one revision at a time to a stable conversation for each subject."""

    def __init__(self, isolated_workspaces: bool = False) -> None:
        # An isolated conversation gets an empty working directory of its own
        # instead of the run's workspace, so it never starts in a directory
        # holding another conversation's checkout: the agent runtime loads
        # plugins, hooks and skills from the working directory.
        self.isolated_workspaces = isolated_workspaces
        # The automation service hands a run the Agent Server URL only on a
        # local Agent Canvas; elsewhere conversations go through the OpenHands API.
        self.agent_url = os.environ.get("AGENT_SERVER_URL")
        self.api_key = os.environ["SESSION_API_KEY"]
        # The automation service sets the variable only when the automation
        # names an agent profile; a run without one launches the default.
        profile_id = os.environ.get("AUTOMATION_AGENT_PROFILE_ID")
        self.profile_is_explicit = bool(profile_id)
        self.profile_id = UUID(profile_id) if profile_id else None
        payload = json.loads(os.environ["AUTOMATION_EVENT_PAYLOAD"])
        self.automation_id = str(payload["automation_id"])
        self._cloud = None if self.agent_url else CloudConversations()
        self._verified_launch_additions: set[str] = set()
        self._verified_restricted_tools: set[str] = set()
        self._selected_llm_profile_ref = None
        self._workspace: RemoteWorkspace | None = None
        self._secrets = {}

    def __enter__(self):
        if self._cloud:
            return self
        if self.profile_id is None:
            # The Agent Server starts a conversation from a profile, and always
            # has an active one: its listing seeds `default` when the store is
            # empty.
            listing = self._agent_server_get("/api/agent-profiles")
            active = (listing or {}).get("active_agent_profile_id")
            if not active:
                raise RuntimeError(
                    "No agent profile is selected and the Agent Server has "
                    "none active"
                )
            self.profile_id = UUID(active)
        _register_tools()
        self._workspace = RemoteWorkspace(
            host=self.agent_url,
            api_key=self.api_key,
            working_dir=os.environ.get("WORKSPACE_BASE", "/workspace"),
        )
        self._workspace.__enter__()
        self._secrets = self._workspace.get_secrets(
            agent_profile_id=str(self.profile_id)
        )
        return self

    def __exit__(self, *args):
        if self._cloud:
            return None
        assert self._workspace is not None
        return self._workspace.__exit__(*args)

    def configure_selected_llm_profile_ref(self, value) -> None:
        """Set the optional worker-level initial LLM profile selection."""
        self._selected_llm_profile_ref = self._normalize_selected_llm_profile_ref(
            value
        )

    @staticmethod
    def _normalize_selected_llm_profile_ref(value):
        if value is None or value == "":
            return None
        if (
            not isinstance(value, str)
            or not value.strip()
            or value.strip() != value
            or len(value) > 64
        ):
            raise ValueError(
                "selected_llm_profile_ref must be a profile name of 1 to 64 characters without surrounding whitespace"
            )
        return value

    def _validate_selected_llm_profile(self, selected_ref: str) -> None:
        if self._cloud:
            pinned_profile_id = self._cloud.validate_llm_profile(
                selected_ref, self.profile_id
            )
            if self.profile_id is None:
                try:
                    self.profile_id = UUID(pinned_profile_id)
                except (TypeError, ValueError) as exc:
                    raise RuntimeError(
                        "Cloud did not return a stable Agent Profile ID for the launch"
                    ) from exc
            return
        if AgentLaunchAdditions is None or "selected_llm_profile_ref" not in getattr(
            AgentLaunchAdditions, "model_fields", {}
        ):
            raise RuntimeError(
                "The installed OpenHands SDK cannot select an initial LLM profile"
            )
        self.verify_agent_launch_additions_support({"selected_llm_profile_ref"})

    def _assert_stored_llm_selection(self, record, selected_ref) -> None:
        """Never send another turn if its persisted initial route is unknown/different."""
        if not record or "selected_llm_profile_ref" not in record:
            if selected_ref is not None and record.get("conversation_id"):
                raise RuntimeError(
                    "Cannot verify the initial LLM profile of this existing conversation; "
                    "refusing to send another message"
                )
            return
        if record.get("selected_llm_profile_ref") != selected_ref:
            raise RuntimeError(
                "The requested initial LLM profile differs from the existing conversation; "
                "refusing to change its route"
            )

    def _conversation_workspace(
        self, conversation_id: UUID, working_dir: str | None = None
    ) -> "LocalWorkspace":
        supplied_workspace = working_dir is not None
        if not supplied_workspace:
            working_dir = self._workspace.working_dir
        if self.isolated_workspaces and not supplied_workspace:
            working_dir = posixpath.join(
                working_dir, "conversations", str(conversation_id)
            )
        return LocalWorkspace(working_dir=working_dir)

    def deliver(
        self,
        subject: str,
        delivery: str,
        prompt: str | Callable[[str], str],
        head: str = "",
        selected_llm_profile_ref: str | None = None,
    ) -> dict[str, str]:
        """Deliver one revision of `subject`, deduping a repeated head.

        `delivery` keys the revision: a second trigger for the same revision
        reuses the conversation without a new turn, and a changed head becomes a
        new delivery. `head` is the revision's commit, and it is the guard that
        matters when two triggers name the same commit - a re-request after the
        bot's own handoff, say - because a delivery key that only counts triggers
        would send a second turn and publish a second review of identical code.
        A conversation already running for this head is reported `in_progress`
        and left alone, whatever the new delivery says. Callers with no revision
        identity leave `head` empty and keep the delivery-key-only behavior.
        `prompt` may be a function of the receiving conversation's id.
        """
        conversation_id = uuid5(NAMESPACE_URL, f"{self.automation_id}:{subject}")
        state_key = f"{_CONVERSATION_KEY_PREFIX}{conversation_id}"
        record = _kv_request(state_key, "GET") or {}
        selected_ref = (
            self._selected_llm_profile_ref
            if selected_llm_profile_ref is None
            else selected_llm_profile_ref
        )
        selected_ref = self._normalize_selected_llm_profile_ref(selected_ref)
        self._assert_stored_llm_selection(record, selected_ref)

        same_delivery = record.get("delivery") == delivery
        same_head = bool(head) and record.get("head") == head
        # Error retries count against one delivery; a new delivery starts over.
        error_retries = int(record.get("error_retries") or 0) if same_delivery else 0
        can_retry = error_retries < _MAX_ERROR_RETRIES

        if self._cloud:
            disposition, conversation_id = self._deliver_cloud(
                record,
                conversation_id,
                subject,
                prompt,
                same_delivery,
                same_head,
                can_retry,
                selected_ref,
            )
        else:
            disposition = self._deliver_local(
                conversation_id,
                prompt,
                same_delivery,
                same_head,
                can_retry,
                selected_ref,
                record,
            )

        if disposition in ("deduplicated", "in_progress"):
            return {
                "disposition": disposition,
                "conversation_id": str(conversation_id),
            }

        new_record = {
            "subject": subject,
            "conversation_id": str(conversation_id),
            "delivery": delivery,
            "head": head or record.get("head") or "",
        }
        if selected_ref is not None:
            new_record["selected_llm_profile_ref"] = selected_ref
        if disposition == "created" and self._cloud:
            new_record["started_at"] = time.time()
        if disposition == "retried":
            error_retries += 1
        if error_retries:
            new_record["error_retries"] = error_retries
        _kv_request(state_key, "PUT", new_record)
        return {
            "disposition": disposition,
            "conversation_id": str(conversation_id),
        }

    def subject_conversation(self, subject: str) -> str | None:
        """The conversation this automation currently delivers `subject` to."""
        conversation_id = uuid5(NAMESPACE_URL, f"{self.automation_id}:{subject}")
        record = _kv_request(f"{_CONVERSATION_KEY_PREFIX}{conversation_id}", "GET")
        return (record or {}).get("conversation_id") or None

    def subject_selected_llm_profile_ref(
        self, subject: str, conversation_id: str
    ) -> str | None:
        """Return a subject's saved launch selection only for its recorded conversation."""
        key_id = uuid5(NAMESPACE_URL, f"{self.automation_id}:{subject}")
        record = _kv_request(f"{_CONVERSATION_KEY_PREFIX}{key_id}", "GET")
        if not record or record.get("conversation_id") != conversation_id:
            raise RuntimeError(
                "Cannot verify the initial LLM profile for this review conversation"
            )
        return self._normalize_selected_llm_profile_ref(
            record.get("selected_llm_profile_ref")
        )

    def llm_provenance(
        self,
        conversation_id: str,
        selected_llm_profile_ref: str | None = None,
    ) -> tuple[str, str] | None:
        """The LLM profile name and model a conversation runs, or None if it is gone.

        Both are read back from the conversation, never from the automation's
        current settings: the server resolves the agent profile when it starts
        the conversation, and a reused conversation keeps that LLM after the
        profile is edited. The model is the conversation's own. The LLM profile
        name comes from the launching agent profile only while that profile is
        still at its launch revision, and is `unknown` otherwise.
        """
        if self._cloud:
            conversation = self._cloud.get(conversation_id)
            if conversation is None:
                return None
            model = conversation.get("llm_model")
        else:
            try:
                conversation = self._agent_server_get(
                    f"/api/conversations/{conversation_id}"
                )
            except HTTPError as exc:
                if exc.code == 404:
                    return None
                raise
            agent = conversation.get("agent") or {}
            model = conversation.get("current_model_id")
            if model is None and agent.get("kind") != "ACPAgent":
                model = (agent.get("llm") or {}).get("model")
        selected_ref = self._normalize_selected_llm_profile_ref(
            selected_llm_profile_ref
        )
        launched = conversation.get("launched_agent_profile") or {}
        profile = selected_ref or "unknown"
        if selected_ref is None and launched.get("agent_profile_id"):
            try:
                if self._cloud:
                    profiles = self._cloud.agent_profiles()
                else:
                    listing = self._agent_server_get("/api/agent-profiles")
                    profiles = (listing or {}).get("profiles") or []
            except Exception as exc:  # noqa: BLE001 - the model is still known
                print(f"Could not read agent profiles: {type(exc).__name__}: {exc}")
                profiles = []
            for item in profiles:
                if str(item.get("id")) == str(launched["agent_profile_id"]):
                    if item.get("revision") == launched.get("revision"):
                        profile = item.get("llm_profile_ref") or "unknown"
                    break
        return profile, model or "unknown"

    def _agent_server_get(self, path: str) -> dict:
        request = Request(
            f"{self.agent_url.rstrip('/')}{path}",
            headers={"X-Session-API-Key": self.api_key},
        )
        with urlopen(request, timeout=90) as response:
            return json.load(response)

    def verify_restricted_launch_support(self, required_tool_types=None) -> None:
        """Verify launch allowlists and required tool registration on the server."""
        required = {"allowed_tool_types", "allowed_skill_names"}
        self.verify_agent_launch_additions_support(required)
        if required_tool_types:
            self._verify_required_tool_registration(required_tool_types)

    def verify_agent_launch_additions_support(self, required) -> None:
        if required <= self._verified_launch_additions:
            return
        try:
            schemas = self._agent_server_get("/openapi.json")["components"]["schemas"]
            properties = schemas["AgentLaunchAdditions"]["properties"]
        except (KeyError, TypeError) as exc:
            raise RuntimeError(
                "The Agent Server does not expose a verifiable AgentLaunchAdditions contract"
            ) from exc
        if not required <= properties.keys():
            missing = ", ".join(sorted(required - properties.keys()))
            capability = (
                "restricted launches"
                if {"allowed_tool_types", "allowed_skill_names"} & set(required)
                else "initial LLM profile selection"
            )
            raise RuntimeError(
                f"The Agent Server cannot enforce {capability}; "
                f"its API contract is missing: {missing}"
            )
        skill_schema = properties.get("allowed_skill_names") or {}
        if (
            isinstance(skill_schema, dict)
            and isinstance(skill_schema.get("minItems"), int)
            and skill_schema["minItems"] > 0
        ):
            raise RuntimeError(
                "The Agent Server cannot enforce an empty Skill allowlist "
                "(allowed_skill_names minItems > 0)"
            )
        tool_schema = properties.get("allowed_tool_types") or {}
        if (
            isinstance(tool_schema, dict)
            and tool_schema.get("type") not in (None, "array")
        ):
            raise RuntimeError(
                "The Agent Server allowed_tool_types schema is not an array"
            )
        self._verified_launch_additions.update(required)

    def _expected_spec_names(self, allowed_tool_types) -> set[str]:
        names = set()
        for tool_type in allowed_tool_types or ():
            if tool_type in _RESTRICTED_TOOL_SPEC_NAMES:
                names.add(_RESTRICTED_TOOL_SPEC_NAMES[tool_type])
            elif tool_type not in _BUILTIN_TOOL_TYPES:
                raise RuntimeError(
                    f"Cannot verify restricted tool type {tool_type!r}: "
                    "the tool is not in the read-only launch registry"
                )
        return names

    def _verify_required_tool_registration(self, allowed_tool_types) -> None:
        expected = self._expected_spec_names(allowed_tool_types)
        missing = expected - self._verified_restricted_tools
        if not missing:
            return
        try:
            registered = self._agent_server_get("/api/tools/")
        except Exception as exc:  # noqa: BLE001 - fail closed on unverifiable catalog
            raise RuntimeError(
                "Cannot verify that the Agent Server has registered the required "
                "restricted tools"
            ) from exc
        if not isinstance(registered, list):
            raise RuntimeError(
                "The Agent Server tool catalog is not a list of registered tools"
            )
        absent = sorted(missing - {str(name) for name in registered})
        if absent:
            raise RuntimeError(
                "The Agent Server is missing required restricted tools: "
                + ", ".join(absent)
            )
        self._verified_restricted_tools.update(missing)

    def verify_reviewer_runtime(self) -> None:
        """Verify the exact production Reviewer sandbox contract before launch."""
        required = frozenset(REVIEWER_ALLOWED_TOOL_TYPES)
        self.verify_restricted_launch_support(required)
        try:
            info = self._agent_server_get("/server_info")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "Cannot verify the Agent Server openhands-tools version for the "
                "restricted Reviewer"
            ) from exc
        version = info.get("tools_version") if isinstance(info, dict) else None
        try:
            ok = isinstance(version, str) and (
                _version_tuple(version) >= _version_tuple(REVIEWER_MIN_TOOLS_VERSION)
            )
        except ValueError:
            ok = False
        if not ok:
            raise RuntimeError(
                "The Agent Server must run openhands-tools >= "
                f"{REVIEWER_MIN_TOOLS_VERSION} to enforce the restricted Reviewer "
                f"(reported: {version!r})"
            )

    @staticmethod
    def _agent_dump(agent) -> dict:
        if hasattr(agent, "model_dump"):
            data = agent.model_dump(mode="json")
        elif isinstance(agent, dict):
            data = agent
        else:
            raise RuntimeError("Cannot inspect the launched agent configuration")
        if not isinstance(data, dict):
            raise RuntimeError("Cannot inspect the launched agent configuration")
        return data

    def _verify_restricted_agent_payload(
        self,
        agent,
        allowed_tool_types,
        allowed_skill_names,
    ) -> None:
        data = self._agent_dump(agent)
        if data.get("kind") not in (None, "Agent"):
            raise RuntimeError(
                "Restricted launch resolved to an unsupported agent kind: "
                f"{data.get('kind')!r}"
            )
        if data.get("mcp_config"):
            raise RuntimeError("Restricted launch retained MCP configuration")
        allowed = set(allowed_tool_types or ())
        actual_allowed = set(data.get("allowed_tool_types") or ())
        if not allowed or actual_allowed != allowed:
            raise RuntimeError(
                "Restricted launch did not preserve the requested tool allowlist "
                f"(expected {sorted(allowed)}, got {sorted(actual_allowed)})"
            )
        expected_specs = self._expected_spec_names(allowed)
        tool_names = {
            str(tool.get("name"))
            for tool in (data.get("tools") or ())
            if isinstance(tool, dict)
        }
        if not tool_names <= expected_specs:
            raise RuntimeError(
                "Restricted launch retained unauthorized tools: "
                f"{sorted(tool_names - expected_specs)}"
            )
        missing_specs = expected_specs - tool_names
        if missing_specs:
            raise RuntimeError(
                "Restricted launch is missing required tools: "
                f"{sorted(missing_specs)}"
            )
        defaults = set(data.get("include_default_tools") or ())
        if not defaults <= allowed:
            raise RuntimeError(
                "Restricted launch retained unauthorized default tools: "
                f"{sorted(defaults - allowed)}"
            )
        if allowed_skill_names is not None:
            expected_skills = set(allowed_skill_names)
            context = data.get("agent_context")
            if not isinstance(context, dict):
                raise RuntimeError(
                    "Restricted launch did not return verifiable Skill state"
                )
            actual_skills = set(context.get("allowed_skill_names") or ())
            if actual_skills != expected_skills:
                raise RuntimeError(
                    "Restricted launch did not preserve the requested Skill "
                    f"allowlist (expected {sorted(expected_skills)}, "
                    f"got {sorted(actual_skills)})"
                )
            configured_skills = {
                str(item.get("name"))
                for item in (context.get("skills") or ())
                if isinstance(item, dict)
            }
            if not configured_skills <= expected_skills:
                raise RuntimeError(
                    "Restricted launch loaded unauthorized Skills: "
                    f"{sorted(configured_skills - expected_skills)}"
                )
            for flag in (
                "load_user_skills",
                "load_public_skills",
                "load_project_skills",
            ):
                if context.get(flag):
                    raise RuntimeError(
                        f"Restricted launch left {flag} enabled"
                    )

    def _existing_restricted_conversation_state(
        self,
        conversation_id,
        allowed_tool_types,
        allowed_skill_names,
    ):
        """Return True if existing matches restrictions, False if invalid, None if absent."""
        try:
            info = self._agent_server_get(
                f"/api/conversations/{conversation_id}"
            )
        except HTTPError as exc:
            if exc.code == 404:
                return None
            raise RuntimeError(
                "Cannot verify the existing conversation before restricted reuse"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - fail closed
            raise RuntimeError(
                "Cannot verify the existing conversation before restricted reuse"
            ) from exc
        if not isinstance(info, dict):
            return False
        if info.get("client_tools"):
            return False
        try:
            self._verify_restricted_agent_payload(
                info.get("agent"), allowed_tool_types, allowed_skill_names
            )
        except RuntimeError:
            return False
        return True

    def _deliver_cloud(
        self,
        record,
        conversation_id,
        subject,
        prompt,
        same_delivery,
        same_head,
        can_retry,
        selected_llm_profile_ref,
    ):
        """Deliver through the OpenHands API; return the disposition and the id.

        The id is the subject's stable one until its conversation can no longer
        take a turn - its start never completed, or its sandbox is gone - and a
        fresh id from then on, because the API does not start an id twice. The
        KV record carries whichever is current.
        """
        current_id = record.get("conversation_id") or conversation_id
        conversation = self._cloud.get(current_id)

        if (
            conversation is not None
            and selected_llm_profile_ref is not None
            and "selected_llm_profile_ref" not in record
        ):
            raise RuntimeError(
                "Cannot verify the initial LLM profile of this existing Cloud conversation; "
                "refusing to send another message"
            )

        if conversation is None:
            started = time.time() - float(record.get("started_at") or 0)
            if started < _CLOUD_START_GRACE_SECONDS:
                # The API is still bringing the subject's conversation up and
                # does not list it yet. Starting another would run two for one
                # subject, so even a new revision waits: the record is left as
                # it is and the next trigger delivers it.
                return "in_progress", current_id
        elif conversation.get("sandbox_status") in ("ERROR", "MISSING"):
            if same_delivery:
                return "deduplicated", current_id
            conversation = None

        if conversation is None:
            new_id = uuid4() if record else conversation_id
            if selected_llm_profile_ref is not None:
                self._validate_selected_llm_profile(selected_llm_profile_ref)
            self._cloud.start(
                new_id,
                self.profile_id,
                subject,
                _render(prompt, new_id),
                selected_llm_profile_ref,
            )
            return "created", new_id

        status = conversation.get("execution_status")
        if status == "running" and (same_delivery or same_head):
            return "in_progress", current_id
        if same_delivery:
            if status in ("idle", "paused"):
                self._cloud.run(conversation)
                return "resumed", current_id
            if status == "error" and can_retry:
                # The delivery matched but its conversation died before the work
                # finished, so send the revision again rather than strand it.
                # The API reports an execution status only while the sandbox
                # runs, so an errored conversation whose sandbox was already
                # paused is not seen here and keeps reporting deduplicated.
                self._cloud.send(conversation, _render(prompt, current_id))
                return "retried", current_id
            return "deduplicated", current_id
        self._cloud.send(conversation, _render(prompt, current_id))
        return "resumed", current_id

    def _deliver_local(
        self,
        conversation_id,
        prompt,
        same_delivery,
        same_head,
        can_retry,
        selected_llm_profile_ref,
        record,
    ) -> str:
        if self._workspace is None:
            raise RuntimeError("AgentConversationDispatcher must be used as a context")

        try:
            conversation = RemoteConversation.attach(
                self._workspace, conversation_id, visualizer=None
            )
            disposition = "resumed"
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            if selected_llm_profile_ref is not None:
                self._validate_selected_llm_profile(selected_llm_profile_ref)
            conversation = RemoteConversation.create(
                self._workspace,
                StartConversationRequest(
                    workspace=self._conversation_workspace(conversation_id),
                    conversation_id=conversation_id,
                    agent_profile_id=self.profile_id,
                    secrets=self._secrets,
                    agent_launch_additions=(
                        AgentLaunchAdditions(
                            selected_llm_profile_ref=selected_llm_profile_ref
                        )
                        if selected_llm_profile_ref is not None
                        else None
                    ),
                    initial_message=SendMessageRequest(
                        content=[TextContent(text=_render(prompt, conversation_id))],
                        run=True,
                    ),
                ),
                visualizer=None,
            )
            disposition = "created"
        try:
            if disposition == "resumed":
                if (
                    selected_llm_profile_ref is not None
                    and "selected_llm_profile_ref" not in record
                ):
                    raise RuntimeError(
                        "Cannot verify the initial LLM profile of this existing conversation; "
                        "refusing to send another message"
                    )
                running = (
                    conversation.state.execution_status
                    == ConversationExecutionStatus.RUNNING
                )
                if running and (same_delivery or same_head):
                    # A turn is already running for this very revision, so a new
                    # trigger is not new work: report the live conversation
                    # rather than starting a second pass beside it.
                    conversation.update_secrets(self._secrets)
                    disposition = "in_progress"
                elif same_delivery:
                    if conversation.state.execution_status in (
                        ConversationExecutionStatus.IDLE,
                        ConversationExecutionStatus.PAUSED,
                    ):
                        conversation.update_secrets(self._secrets)
                        conversation.run(blocking=False)
                    elif (
                        conversation.state.execution_status
                        == ConversationExecutionStatus.ERROR
                        and can_retry
                    ):
                        # The delivery matched but its conversation died before
                        # the work finished, so send the revision again rather
                        # than strand it.
                        conversation.update_secrets(self._secrets)
                        conversation.send_message(_render(prompt, conversation_id))
                        conversation.run(blocking=False)
                        disposition = "retried"
                    else:
                        disposition = "deduplicated"
                else:
                    # A changed head, or a head a human clarified since, is new
                    # work on the same subject: reuse the conversation and send
                    # the revision as its next turn.
                    conversation.update_secrets(self._secrets)
                    conversation.send_message(_render(prompt, conversation_id))
                    conversation.run(blocking=False)
        finally:
            conversation.close()
        return disposition

    def review_snapshot(self, conversation_id):
        if self._cloud:
            conversation = self._cloud.get(conversation_id)
            if conversation is None:
                return "missing", ""
            status = conversation.get("execution_status", "unknown")
            if status != "finished":
                return status, ""
            result = self._cloud._request(
                "GET",
                f"{conversation['conversation_url']}/agent_final_response",
                headers={"X-Session-API-Key": conversation["session_api_key"]},
            )
            return status, result.get("response", "")
        headers = {"X-Session-API-Key": self.api_key}
        base = f"{self.agent_url.rstrip('/')}/api/conversations/{conversation_id}"
        try:
            with urlopen(Request(base, headers=headers), timeout=90) as response:
                status = json.load(response).get("execution_status", "unknown")
        except HTTPError as exc:
            if exc.code == 404:
                return "missing", ""
            raise
        if status != "finished":
            return status, ""
        with urlopen(
            Request(base + "/agent_final_response", headers=headers), timeout=90
        ) as response:
            return status, json.load(response).get("response", "")

    def start_review_work(
        self,
        conversation_id,
        subject,
        prompt,
        skills=None,
        *,
        system_message_suffix=None,
        allowed_tool_types=None,
        allowed_skill_names=None,
        max_iterations=500,
        workspace_path=None,
        selected_llm_profile_ref=None,
        conversation_secrets=None,
    ):
        if selected_llm_profile_ref is None:
            selected_llm_profile_ref = self._selected_llm_profile_ref
        selected_llm_profile_ref = self._normalize_selected_llm_profile_ref(
            selected_llm_profile_ref
        )
        restricted = any(
            value is not None
            for value in (
                skills,
                system_message_suffix,
                allowed_tool_types,
                allowed_skill_names,
                workspace_path,
            )
        )
        if self._cloud:
            if restricted:
                raise RuntimeError(
                    "Cloud conversations cannot enforce per-conversation tool, "
                    "Skill, or workspace restrictions"
                )
            if selected_llm_profile_ref is not None:
                self._validate_selected_llm_profile(selected_llm_profile_ref)
            self._cloud.start(
                UUID(conversation_id),
                self.profile_id,
                subject,
                prompt,
                selected_llm_profile_ref,
            )
            return str(conversation_id)
        if self._workspace is None:
            raise RuntimeError("Dispatcher must be used as a context")

        additions = None
        tool_module_qualnames = {}
        if selected_llm_profile_ref is not None:
            self._validate_selected_llm_profile(selected_llm_profile_ref)
            additions = AgentLaunchAdditions(
                selected_llm_profile_ref=selected_llm_profile_ref
            )
        if restricted:
            self.verify_restricted_launch_support(allowed_tool_types)
            fields = getattr(AgentLaunchAdditions, "model_fields", {})
            required = {"allowed_tool_types", "allowed_skill_names", "skills"}
            if AgentLaunchAdditions is None or not required <= fields.keys():
                raise RuntimeError(
                    "The installed OpenHands SDK cannot enforce the required "
                    "planning launch restrictions"
                )
            launch_values = {
                "skills": skills,
                "system_message_suffix_append": system_message_suffix,
                "allowed_tool_types": (
                    sorted(allowed_tool_types)
                    if allowed_tool_types is not None
                    else None
                ),
                "allowed_skill_names": (
                    sorted(allowed_skill_names)
                    if allowed_skill_names is not None
                    else None
                ),
            }
            if selected_llm_profile_ref is not None:
                launch_values["selected_llm_profile_ref"] = selected_llm_profile_ref
            additions = AgentLaunchAdditions(**launch_values)
            for tool_type, (module_name, class_name) in (
                _RESTRICTED_TOOL_MODULES.items()
            ):
                if tool_type not in (allowed_tool_types or ()):
                    continue
                try:
                    module = __import__(module_name, fromlist=[class_name])
                    tool_class = getattr(module, class_name)
                except (ImportError, AttributeError) as exc:
                    raise RuntimeError(
                        f"The restricted tool {tool_type} is unavailable in the "
                        "worker SDK"
                    ) from exc
                tool_module_qualnames[tool_class.name] = tool_class.__module__

        cid = UUID(conversation_id)
        if restricted:
            existing = self._existing_restricted_conversation_state(
                cid, allowed_tool_types, allowed_skill_names
            )
            if existing is True:
                return str(cid)
            if existing is False:
                # Never attach to an existing conversation whose capabilities
                # cannot be proven restricted; start a fresh restricted one.
                cid = uuid4()
        else:
            try:
                conversation = RemoteConversation.attach(
                    self._workspace, cid, visualizer=None
                )
                conversation.close()
                return str(cid)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise

        supplied_secrets = (
            self._secrets if conversation_secrets is None else conversation_secrets
        )
        conversation = RemoteConversation.create(
            self._workspace,
            StartConversationRequest(
                workspace=self._conversation_workspace(
                    cid, working_dir=workspace_path
                ),
                conversation_id=cid,
                agent_profile_id=self.profile_id,
                secrets=supplied_secrets,
                max_iterations=max_iterations,
                tool_module_qualnames=tool_module_qualnames,
                agent_launch_additions=additions,
                initial_message=SendMessageRequest(
                    content=[TextContent(text=_render(prompt, cid))],
                    run=not restricted,
                ),
            ),
            visualizer=None,
        )
        try:
            if restricted:
                # Verify the server-resolved agent before allowing the first
                # model turn to run. Never trust the request/schema alone.
                self._verify_restricted_agent_payload(
                    conversation.agent, allowed_tool_types, allowed_skill_names
                )
                conversation.run(blocking=False)
        finally:
            conversation.close()
        return str(cid)

    def assessment_snapshot(self, conversation_id):
        """Return the completed response and the Skills the Agent invoked."""
        if self._cloud:
            raise RuntimeError(
                "Cloud conversations do not expose verified Skill invocation "
                "or restricted planning state"
            )
        headers = {"X-Session-API-Key": self.api_key}
        base = f"{self.agent_url.rstrip('/')}/api/conversations/{conversation_id}"
        try:
            with urlopen(Request(base, headers=headers), timeout=90) as response:
                info = json.load(response)
        except HTTPError as exc:
            if exc.code == 404:
                return "missing", "", ()
            raise
        status = info.get("execution_status", "unknown")
        if status != "finished":
            return status, "", tuple(info.get("invoked_skills") or ())
        with urlopen(
            Request(base + "/agent_final_response", headers=headers), timeout=90
        ) as response:
            result = json.load(response)
        return (
            status,
            result.get("response", ""),
            tuple(info.get("invoked_skills") or ()),
        )


class ReviewCoordination:
    """CAS against this Automation's existing KV namespace and runtime identity.

    The Automation service already scopes KV tokens and runtime credentials to
    the run's Automation identity. Reusing that identity gives each Automation
    instance an isolated namespace without introducing separate coordination
    secrets. Explicit arguments remain available for callers that coordinate a
    different authorized Automation namespace.
    """

    def __init__(
        self,
        namespace=None,
        api_key=None,
        *,
        credential_header="Authorization",
        credential_prefix="Bearer ",
    ):
        if namespace is None:
            raw = os.environ.get("AUTOMATION_EVENT_PAYLOAD", "")
            if not raw:
                raise RuntimeError(
                    "Automation event payload with automation_id is required for "
                    "structured review coordination"
                )
            try:
                namespace = json.loads(raw)["automation_id"]
            except (json.JSONDecodeError, KeyError, TypeError):
                raise RuntimeError(
                    "Automation event payload is missing a valid automation_id"
                ) from None
        try:
            self.automation_id = str(UUID(str(namespace)))
        except (ValueError, TypeError, AttributeError):
            raise RuntimeError(
                "Structured review coordination requires a valid Automation ID"
            ) from None
        key = api_key
        if not key:
            key = os.environ.get("AUTOMATION_KV_TOKEN", "")
            if key:
                self._verify_kv_token_identity(key, self.automation_id)
        if not key:
            key = (
                os.environ.get("AUTOMATION_CALLBACK_API_KEY", "")
                if os.environ.get("AGENT_SERVER_URL")
                else os.environ.get("OPENHANDS_API_KEY", "")
            )
        if not key:
            key = (
                os.environ.get("OPENHANDS_API_KEY", "")
                or os.environ.get("AUTOMATION_CALLBACK_API_KEY", "")
            )
        if not key:
            raise RuntimeError(
                "Structured review coordination requires AUTOMATION_KV_TOKEN or "
                "the runtime Automation API credential"
            )
        base = os.environ.get("AUTOMATION_API_URL", "").rstrip("/")
        if not base:
            raise RuntimeError(
                "Structured review coordination requires AUTOMATION_API_URL"
            )
        self.query = urlencode({"automation_id": self.automation_id})
        self.base = base
        self.headers = {
            credential_header: f"{credential_prefix}{key}",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _verify_kv_token_identity(token, automation_id):
        parts = token.split(".")
        if len(parts) != 3:
            raise RuntimeError(
                "AUTOMATION_KV_TOKEN is not a valid Automation KV token"
            )
        try:
            padded = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(padded.encode()))
            token_id = str(UUID(str(claims["automation_id"])))
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError):
            raise RuntimeError(
                "AUTOMATION_KV_TOKEN is not a valid Automation KV token"
            ) from None
        if token_id != automation_id:
            raise RuntimeError(
                "AUTOMATION_KV_TOKEN does not match the running Automation identity"
            )

    def request(self, key, method="GET", value=None, condition=""):
        request = Request(
            f"{self.base}/v1/kv/{key}?{self.query}&{condition}",
            data=None if value is None else json.dumps(value).encode(),
            headers=self.headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=90) as response:
                return json.load(response)
        except HTTPError as exc:
            if method == "GET" and exc.code == 404:
                return None
            raise

    def claim(self, subject, *, existing_only=False):
        key = "review-work-" + str(uuid5(NAMESPACE_URL, subject))
        for _ in range(5):
            current = self.request(key, condition="meta=true")
            if current is None and existing_only:
                return None
            value = (current or {}).get("value") or {}
            if value.get("lease_until", 0) > time.time():
                return None
            value = {**value, "owner": str(uuid4()), "lease_until": time.time() + 180}
            condition = f"if_version={current['version']}" if current else "nx=true"
            try:
                self.request(key, "PUT", value, condition)
                return ReviewLease(self, key, value)
            except HTTPError as exc:
                if exc.code != 409:
                    raise
        return None


class ReviewLease:
    def __init__(self, store, key, value):
        self.store, self.key, self.value = store, key, value
        self.owner = value["owner"]

    def save(self, **changes):
        for _ in range(5):
            current = self.store.request(self.key, condition="meta=true")
            value = current["value"]
            if (
                value.get("owner") != self.owner
                or value.get("lease_until", 0) <= time.time()
            ):
                raise RuntimeError("Review lease lost; refusing side effects")
            updated = {**self.value, **changes}
            try:
                self.store.request(
                    self.key, "PUT", updated, f"if_version={current['version']}"
                )
                self.value = updated
                return
            except HTTPError as exc:
                if exc.code != 409:
                    raise
        raise RuntimeError("Review coordination contention; retry next scan")

    def release(self):
        self.save(lease_until=0)
