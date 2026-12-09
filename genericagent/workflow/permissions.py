from __future__ import annotations

from dataclasses import dataclass, field

from genericagent.workflow.models import DEFAULT_PERMISSION_PROFILE


INHERIT_CURRENT_PERMISSIONS = DEFAULT_PERMISSION_PROFILE
READ_ONLY = "read_only"
VERIFY = "verify"
RESTRICTED_MCP = "restricted_mcp"
EXPLICIT_APPROVAL = "explicit_approval"

# Roles whose value comes from being unable to author the artifact they judge.
# A verifier that can write can fabricate the evidence it is supposed to
# collect, so the host removes that capability instead of relying on the prompt
# asking it not to. Mirrors Step-Code's read-only `qa` tool profile.
EVIDENCE_ROLES = frozenset({"verification", "review"})

# Single source of truth for "this tool changes state". The read-only profile
# denies exactly these, and the runtime uses the same set to record observed
# mutation evidence (a fact) instead of predicting "is this a coding task"
# from model-declared roles.
MUTATING_TOOL_NAMES = frozenset({"file_write", "file_patch", "file_multi_patch"})
EXECUTE_TOOL_NAMES = frozenset({"code_run", "web_execute_js"})
DENIED_READ_ONLY_STATIC_TOOLS = MUTATING_TOOL_NAMES | EXECUTE_TOOL_NAMES
# Team control-plane tools change task-board metadata and deliver messages; they
# do not mutate the workspace.  CC keeps this surface available to read-only
# teammates so a task can be claimed, blocked, completed, or reported without
# granting file-write/execute capability.
TEAM_CONTROL_PLANE_TOOLS = frozenset({
    "send_message",
    "task_create",
    "task_get",
    "task_update",
    "task_list",
    "team_status",
})
ALLOWED_READ_ONLY_STATIC_TOOLS = frozenset({
    # `file_glob` / `file_grep` are pure reads. Their names carry no read/list
    # prefix, so leaving them out of this set made a read-only profile refuse a
    # directory listing with reason="read_only_static_unknown" -- which reads like
    # "no such tool" from the model's side. Keep in sync with
    # `core/permissions/policy.py::_STATIC_READ_TOOLS`.
    "file_read", "file_glob", "file_grep",
    "web_scan", "web_fetch", "no_tool", "ask_user", "load_skill", "structured_output",
}) | TEAM_CONTROL_PLANE_TOOLS
READ_ONLY_NAME_PREFIXES = ("read", "list", "get", "scan", "search", "show", "status", "inspect", "query", "fetch")
READ_ONLY_NAME_PARTS = ("_read", "_list", "_get", "_scan", "_search", "_show", "_status", "_query", "_fetch")


@dataclass(frozen=True)
class PermissionDecision:
    action: str
    reason: str
    profile: str = INHERIT_CURRENT_PERMISSIONS
    tool_name: str = ""
    details: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.action not in {"allow", "deny", "ask"}:
            raise ValueError(f"invalid permission action: {self.action}")

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "reason": self.reason,
            "profile": self.profile,
            "toolName": self.tool_name,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class McpToolName:
    server: str
    tool: str


class ToolPermissionPolicy:
    def __init__(self, *, profile: str = INHERIT_CURRENT_PERMISSIONS, options: dict | None = None):
        self.profile = profile or INHERIT_CURRENT_PERMISSIONS
        self.options = dict(options or {})

    def evaluate(self, tool_name: str, args: dict | None = None) -> PermissionDecision:
        tool_name = str(tool_name or "")
        if self.profile == INHERIT_CURRENT_PERMISSIONS:
            return self._decision("allow", "inherit_current", tool_name)
        if self.profile == READ_ONLY:
            return self._evaluate_read_only(tool_name)
        if self.profile == VERIFY:
            return self._evaluate_verify(tool_name)
        if self.profile == RESTRICTED_MCP:
            return self._evaluate_restricted_mcp(tool_name)
        if self.profile == EXPLICIT_APPROVAL:
            return self._decision("ask", "explicit_approval_required", tool_name)
        return self._decision("deny", "unknown_permission_profile", tool_name)

    def _evaluate_read_only(self, tool_name: str) -> PermissionDecision:
        if is_mcp_tool_name(tool_name):
            parsed = parse_mcp_tool_name(tool_name)
            if _is_read_only_name(parsed.tool):
                return self._decision("allow", "read_only_mcp_read", tool_name, {"server": parsed.server, "mcpTool": parsed.tool})
            return self._decision("deny", "read_only_mcp_unknown", tool_name, {"server": parsed.server, "mcpTool": parsed.tool})
        if tool_name in DENIED_READ_ONLY_STATIC_TOOLS:
            return self._decision("deny", "read_only_static_write_or_execute", tool_name)
        if tool_name in ALLOWED_READ_ONLY_STATIC_TOOLS or _is_read_only_name(tool_name):
            return self._decision("allow", "read_only_static_safe", tool_name)
        return self._decision("deny", "read_only_static_unknown", tool_name)

    def _evaluate_verify(self, tool_name: str) -> PermissionDecision:
        """Read + execute, never mutate.

        Verification and review need to run commands to produce evidence, so
        they are not plain read-only. They must not be able to edit the code
        under test, which is the one capability that would let them manufacture
        their own evidence.
        """

        if tool_name in MUTATING_TOOL_NAMES:
            return self._decision("deny", "verify_profile_no_mutation", tool_name)
        if tool_name in EXECUTE_TOOL_NAMES:
            return self._decision("allow", "verify_profile_execute_allowed", tool_name)
        return self._evaluate_read_only(tool_name)

    def _evaluate_restricted_mcp(self, tool_name: str) -> PermissionDecision:
        if not is_mcp_tool_name(tool_name):
            return self._decision("allow", "restricted_mcp_static_allowed", tool_name)
        parsed = parse_mcp_tool_name(tool_name)
        details = {"server": parsed.server, "mcpTool": parsed.tool}
        if tool_name in _option_set(self.options, "denied_mcp_tools"):
            return self._decision("deny", "restricted_mcp_tool_denied", tool_name, details)
        if parsed.server in _option_set(self.options, "denied_mcp_servers"):
            return self._decision("deny", "restricted_mcp_server_denied", tool_name, details)
        if tool_name in _option_set(self.options, "allowed_mcp_tools"):
            return self._decision("allow", "restricted_mcp_tool_allowed", tool_name, details)
        if parsed.server in _option_set(self.options, "allowed_mcp_servers"):
            return self._decision("allow", "restricted_mcp_server_allowed", tool_name, details)
        return self._decision("deny", "restricted_mcp_not_allowed", tool_name, details)

    def _decision(self, action: str, reason: str, tool_name: str, details: dict | None = None) -> PermissionDecision:
        return PermissionDecision(action=action, reason=reason, profile=self.profile, tool_name=tool_name, details=dict(details or {}))


def is_mcp_tool_name(tool_name: str) -> bool:
    return str(tool_name or "").startswith("mcp__")


def parse_mcp_tool_name(tool_name: str) -> McpToolName:
    parts = str(tool_name or "").split("__", 2)
    if len(parts) != 3 or parts[0] != "mcp":
        return McpToolName(server="", tool=str(tool_name or ""))
    return McpToolName(server=parts[1], tool=parts[2])


def build_permission_event(event_type: str, *, context: dict | None, tool_name: str, decision: PermissionDecision) -> dict:
    context = dict(context or {})
    return {
        "type": event_type,
        "runId": context.get("runId") or context.get("run_id"),
        "jobId": context.get("jobId") or context.get("job_id"),
        "toolName": tool_name,
        "profile": context.get("permissionProfile") or context.get("permission_profile") or decision.profile,
        "decision": decision.action,
        "reason": decision.reason,
        "permission": decision.to_dict(),
    }


def _option_set(options: dict, key: str) -> set[str]:
    value = options.get(key) or []
    if isinstance(value, str):
        value = [value]
    return {str(item) for item in value}


def _is_read_only_name(name: str) -> bool:
    lowered = str(name or "").lower().replace("-", "_")
    return lowered.startswith(READ_ONLY_NAME_PREFIXES) or any(part in lowered for part in READ_ONLY_NAME_PARTS)
