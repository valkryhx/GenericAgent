from __future__ import annotations

import copy
import itertools
import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from genericagent.core import listing_cache
from genericagent import paths


PROJECT_ROOT = paths.PROJECT_ROOT
DEFAULT_ROOT = paths.SESSIONS_DIR

# Process-monotonic write counter. Persisted per event as ``seq`` so
# ``list_sessions`` can break filesystem-mtime ties deterministically: on
# platforms with coarse timestamp resolution (e.g. Windows ~15ms) several
# rapid appends can share the same mtime, and glob order is not creation
# order. The seq reflects true write order within a process run.
_event_seq = itertools.count(1)

# The preamble GA prepends to every team_mode spawn message
# (genericagent/agents/tasks.py::team_task_protocol). A transcript whose FIRST
# user turn starts with it was written by a child process, never by the user.
TEAM_TASK_PROTOCOL_PREAMBLE = "[TEAM TASK PROTOCOL]"

# Children write their own transcript under ``<parent>/subagents/sessions``
# (CC m0279 ``lht()`` keeps agent transcripts under ``<session>/subagents``).
SUBAGENT_SESSIONS_DIRNAME = "sessions"


@dataclass
class TranscriptTurn:
    turn_id: int
    user_text: str
    assistant_text: str
    backend_history_before: list
    backend_history_after: list
    anchor_uuid: str = ""
    first_uuid: str = ""
    last_uuid: str = ""
    # Tool calls and their outputs, in emission order.
    #
    # A v2 transcript stores the API's raw content blocks, so ``tool_use`` /
    # ``tool_result`` are already on disk with full ``input`` and ``content``.
    # They used to be dropped here: ``_message_text_from_blocks`` keeps only
    # ``type == "text"``, so a resumed session rendered prose and nothing else --
    # the user lost every tool call, MCP call and their outputs.
    #
    # Claude Code 319 keeps the same data structured rather than flattening it
    # (``m0591:45435 jke()`` returns ``{text, toolUses}``, and ``m0591:46116 zWo()``
    # pairs calls with results by ``tool_use_id``). These two lists are GA's
    # equivalent; the Ink UI renders them into the same ``● tool(args)`` chips a
    # live turn produces.
    tool_uses: list = field(default_factory=list)
    tool_results: list = field(default_factory=list)
    # Assistant reasoning, one entry per ``thinking`` block (a turn can have several).
    #
    # Also dropped by the text projection before this: the model's reasoning was on
    # disk but never reached the UI, live or resumed. CC 319 renders thinking as a
    # collapsible block (``m0591:214511 lio()`` -> ``latestThinkingSummary``), so GA
    # shows a one-line summary collapsed and the full text on Ctrl+O, matching how
    # tool arguments already behave.
    thinking: list = field(default_factory=list)
    # Every block of the turn in emission order: ``thinking`` / ``text`` /
    # ``tool_use`` / ``tool_result``, flattened across the messages of the turn.
    #
    # The three lists above answer "which blocks exist"; this one answers "in what
    # order they happened". Both are needed, and the order is not derivable from
    # the others: a v2 turn is one assistant message per step
    # (``thinking -> text -> tool_use``) followed by a tool_result message, so
    # flattening by *type* loses the interleaving. The UI then has no choice but to
    # paint all reasoning above everything and all tool chips below everything --
    # which is exactly what users saw ("all thinking at the front, all tool calls at
    # the end"), while the live turn, which never flattens, was correct.
    #
    # Item shapes (``kind`` discriminates):
    #   {"kind": "thinking", "text": str}
    #   {"kind": "text", "text": str}
    #   {"kind": "tool_use", "id": str, "tool": str, "input": str}      (input is JSON text)
    #   {"kind": "tool_result", "toolUseId": str, "text": str, "isError": bool}
    blocks: list = field(default_factory=list)
    # Messages the user typed *while this turn was running* ("steering").
    #
    # They are not content blocks: the queue hands them to the model by folding them
    # into a later request, so no human `message` event is ever written for them. The
    # only surviving copy is the wrapped block inside some later message's text, which
    # `_collect_steering_prompts()` parses back out.
    #
    # Without this a resumed turn read as "the agent answered a question that is
    # nowhere on screen": the prose and tools were all there, the question was not.
    steering: list = field(default_factory=list)


@dataclass(frozen=True)
class SessionIdentity:
    original_cwd: str | None = None
    project_root: str | None = None
    launch_cwd: str | None = None
    project_key: str | None = None
    data_root: str | None = None
    layout: str | None = None


@dataclass
class LoadedSession:
    path: str
    session_id: str
    mtime: float
    preview: str
    rounds: int
    ui_messages: list
    backend_history: list
    turns: list[TranscriptTurn] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    last_seq: int = 0
    last_message_uuid: str = ""
    events: list = field(default_factory=list)
    resumed_from_v1: bool = False
    branch_rounds: int = 0
    working_state: dict | None = None
    working_states: dict = field(default_factory=dict)
    identity: SessionIdentity | None = None
    # Goal state reconstructed on load. ``active_goal`` is the last snapshot
    # event; ``terminal_goal`` the last met/failed badge; ``pending_goal_condition``
    # is the CC ``yLt`` view: the condition of the most recent goal_status that
    # is neither met nor failed (None when the latest one is resolved).
    active_goal: dict | None = None
    terminal_goal: dict | None = None
    pending_goal_condition: str | None = None


@dataclass
class SessionSummary:
    """Lightweight ``/resume`` listing row -- not a restorable session.

    Listing runs on every picker open (and twice per resume), so it must not pay
    for a full restore: ``load_session()`` parses every event and deep-copies the
    backend history of every turn, while the picker only needs identity, preview,
    round count and the user texts (``continue_cmd`` uses those to hide a legacy
    log a transcript already covers).  There is deliberately no ``ui_messages`` /
    ``backend_history`` here -- call ``load_session()`` when the data is needed.
    """

    path: str
    session_id: str
    mtime: float
    preview: str
    rounds: int
    last_seq: int = 0
    user_texts: list = field(default_factory=list)


@dataclass
class RestoreResult:
    ok: bool
    message: str
    session: LoadedSession | None = None


def _now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _as_int_or_none(value):
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _root(root=None):
    return Path(root) if root is not None else DEFAULT_ROOT


def new_session_id():
    return "session_" + uuid.uuid4().hex


def session_path(session_id, root=None):
    return _root(root) / f"{session_id}.jsonl"


def is_transcript_path(path):
    return str(path or "").lower().endswith(".jsonl")


def append_event(path, event):
    append_events(path, (event,))


def append_events(path, events):
    """单次 open('a') 批量刷盘多条 JSONL 事件，将每回合 20+ 次开闭文件降为 1 次。"""
    if not events:
        return
    p = Path(path)
    buf = []
    for raw in events:
        event = dict(raw)
        event.setdefault("seq", next(_event_seq))
        buf.append(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
    payload = "".join(buf)
    with _transcript_write_lock:
        try:
            fh = p.open("a", encoding="utf-8", errors="replace")
        except FileNotFoundError:
            p.parent.mkdir(parents=True, exist_ok=True)
            fh = p.open("a", encoding="utf-8", errors="replace")
        with fh:
            fh.write(payload)


def transcript_schema_version():
    """Return the writer schema for new sessions (``2`` by default).

    ``GA_TRANSCRIPT_SCHEMA=v1`` is the emergency writer rollback switch. It
    affects only newly created sessions; existing v1 files are always read by
    the legacy parser and are never rewritten in place.
    """
    value = str(os.environ.get("GA_TRANSCRIPT_SCHEMA", "v2") or "v2").strip().lower()
    return 1 if value in {"1", "v1", "legacy"} else 2


def create_session(root=None, cwd=None, session_id=None, frontend=None, schema=None, identity=None):
    sid = session_id or new_session_id()
    path = session_path(sid, root=root)
    schema = int(schema or transcript_schema_version())
    event = {
        "version": schema,
        "type": "session_start",
        "session_id": sid,
        "created_at": _now_iso(),
        "cwd": cwd or os.getcwd(),
        "frontend": frontend,
    }
    if schema == 2:
        event["schema"] = 2
    if identity:
        for key in ("original_cwd", "project_root", "launch_cwd", "project_key", "data_root", "layout",
                    "agent_kind", "parent_session_id"):
            value = identity.get(key) if isinstance(identity, dict) else getattr(identity, key, None)
            if value is not None:
                event[key] = str(value)
    append_event(path, event)
    return str(path)


def record_turn(path, *, session_id, turn_id, source, user_text, assistant_text,
                backend_history_before, backend_history_after):
    if _detect_session_version(path) == 2:
        raise ValueError("record_turn is v1-only; use record_agent_turn/append_message for v2")
    append_event(path, {
        "version": 1,
        "type": "turn",
        "session_id": session_id,
        "turn_id": int(turn_id),
        "created_at": _now_iso(),
        "source": source,
        "user_text": user_text or "",
        "assistant_text": assistant_text or "",
        "backend_history_before": copy.deepcopy(backend_history_before or []),
        "backend_history_after": copy.deepcopy(backend_history_after or []),
    })


def record_compact(path, *, session_id, message, backend_history_after):
    version = _detect_session_version(path)
    append_event(path, {
        "version": version,
        "type": "compact",
        "session_id": session_id,
        "created_at": _now_iso(),
        "message": message or "",
        "backend_history_after": copy.deepcopy(backend_history_after or []),
    })


def record_rewind(path, *, session_id, keep_turns, backend_history_after):
    version = _detect_session_version(path)
    append_event(path, {
        "version": version,
        "type": "rewind",
        "session_id": session_id,
        "created_at": _now_iso(),
        "keep_turns": max(0, int(keep_turns or 0)),
        "backend_history_after": copy.deepcopy(backend_history_after or []),
    })


def _tool_blocks_from_message(event):
    """Extract ``tool_use`` / ``tool_result`` blocks for the UI projection.

    Returns ``(tool_uses, tool_results)``. ``tool_uses`` items are
    ``{"id", "tool", "input"}`` where ``input`` is the raw JSON string of the
    call's arguments — the Ink UI's ``formatToolBlock`` parses it exactly the way
    it parses a live ``[Action]`` chip, so resumed and live rows are identical.

    ``tool_results`` items are ``{"toolUseId", "text", "isError"}``, keyed by
    ``tool_use_id`` so the UI can pair each call with its output (CC 319 does the
    same pairing in ``zWo()``, ``m0591:46116``).
    """
    blocks = event.get("blocks")
    if not isinstance(blocks, list):
        return [], []
    uses, results = [], []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "tool_use":
            name = block.get("name")
            if not isinstance(name, str) or not name:
                continue
            args = block.get("input")
            try:
                args_text = json.dumps(args, ensure_ascii=False) if args is not None else ""
            except (TypeError, ValueError):
                args_text = str(args or "")
            uses.append({
                "id": str(block.get("id") or ""),
                "tool": name,
                "input": args_text,
            })
        elif kind == "tool_result":
            content = block.get("content")
            if isinstance(content, list):
                # An Anthropic tool_result may carry text blocks instead of a string.
                pieces = []
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        pieces.append(part["text"])
                text = chr(10).join(pieces)
            elif isinstance(content, str):
                text = content
            else:
                text = "" if content is None else str(content)
            results.append({
                "toolUseId": str(block.get("tool_use_id") or ""),
                "text": text,
                "isError": bool(block.get("is_error")),
            })
    return uses, results


def _thinking_blocks_from_message(event):
    """Extract ``thinking`` / ``redacted_thinking`` text blocks.

    The model's reasoning sits in the transcript alongside prose and tool calls but
    was dropped by the text projection, so it never reached the UI — not on resume
    and (as it turned out) not even live. CC 319 renders it as a collapsible block
    (``m0591:214511 lio()``); GA shows a one-line summary collapsed and the full
    text on Ctrl+O.
    """
    blocks = event.get("blocks")
    if not isinstance(blocks, list):
        return []
    out = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "thinking":
            text = block.get("thinking")
        elif kind == "redacted_thinking":
            # Redacted blocks carry no readable text; keep the marker so the UI can
            # say "reasoning withheld" instead of silently omitting the step.
            text = ""
        else:
            continue
        out.append(str(text or ""))
    return out


def _ordered_blocks_from_message(event):
    """Every displayable block of one message, in the order the API emitted them.

    Complements ``_tool_blocks_from_message`` / ``_thinking_blocks_from_message``
    rather than replacing them: those answer "which blocks exist" for the three
    type-bucketed lists, this answers "in what order" for the ``blocks`` field.

    Reuses the same per-block shaping so the UI has exactly one item contract —
    tool ``input`` stays a JSON string (``formatToolBlock`` parses it), and prose
    is ``text`` blocks only, so it never duplicates content the three lists hold.
    """
    raw = event.get("blocks")
    if not isinstance(raw, list):
        return []
    out = []
    for block in raw:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "thinking":
            out.append({"kind": "thinking", "text": str(block.get("thinking") or "")})
        elif kind == "redacted_thinking":
            out.append({"kind": "thinking", "text": ""})
        elif kind == "text":
            value = block.get("text")
            if isinstance(value, str) and value.strip():
                out.append({"kind": "text", "text": value})
        elif kind == "tool_use":
            uses, _ = _tool_blocks_from_message({"blocks": [block]})
            for use in uses:
                out.append({"kind": "tool_use", **use})
        elif kind == "tool_result":
            _, results = _tool_blocks_from_message({"blocks": [block]})
            for result in results:
                out.append({"kind": "tool_result", **result})
    return out


def _strip_steering_wrappers(text):
    """Remove ``[GA_USER_MIDTURN_MESSAGE]…[/…]`` blocks from display text.

    The wrapper is model-facing framing. A human message that contains one is not
    showing the user's words verbatim, so the block is cut and the remainder kept.
    """
    value = str(text or "")
    if "[GA_USER_MIDTURN_MESSAGE]" not in value:
        return value
    from genericagent.core.pending_input import WRAP_PREFIX, WRAP_SUFFIX

    out = []
    cursor = 0
    while True:
        start = value.find(WRAP_PREFIX, cursor)
        if start < 0:
            out.append(value[cursor:])
            break
        out.append(value[cursor:start])
        end = value.find(WRAP_SUFFIX, start)
        cursor = len(value) if end < 0 else end + len(WRAP_SUFFIX)
    return "".join(out).strip()


def _collect_steering_prompts(event, target, turn_id):
    """Recover mid-turn user messages that only survive inside a wrapped block.

    Adds them to ``target[turn_id]['steering']`` in emission order. Kept separate from
    the block projection because a steering prompt is not a content block of the turn —
    it is a message the user sent *during* it, which the queue folded into a later
    request instead of creating a human `message` event.
    """
    from genericagent.core.pending_input import extract_steering_prompts

    pieces = []
    text = event.get("text")
    if isinstance(text, str):
        pieces.extend(extract_steering_prompts(text))
    for block in event.get("blocks") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            pieces.extend(extract_steering_prompts(block.get("text")))
    if not pieces:
        return
    bucket = target.setdefault(turn_id, [])
    for piece in pieces:
        if piece not in bucket:
            bucket.append(piece)


def _message_text_from_blocks(blocks):
    parts = []
    for block in blocks or []:
        if isinstance(block, dict) and block.get("type") == "text":
            value = block.get("text")
            if isinstance(value, str) and value.strip():
                parts.append(value)
    return chr(10).join(parts).strip()


def _message_from_v2_event(event):
    role = str(event.get("role") or "user")
    blocks = event.get("blocks")
    if not isinstance(blocks, list):
        text = str(event.get("text") or "")
        blocks = [{"type": "text", "text": text}] if text else []
    return {"role": role, "content": copy.deepcopy(blocks)}


def append_message(path, *, session_id, role, blocks, origin=None, parent_uuid=None,
                   turn_id=None, text="", uuid_value=None):
    event_uuid = str(uuid_value or uuid.uuid4().hex)
    event = {
        "version": 2,
        "type": "message",
        "session_id": session_id,
        "uuid": event_uuid,
        "parent_uuid": parent_uuid,
        "turn_id": None if turn_id is None else int(turn_id),
        "role": str(role or "user"),
        "blocks": copy.deepcopy(blocks or []),
        "created_at": _now_iso(),
    }
    if origin is not None:
        event["origin"] = copy.deepcopy(origin)
    if text:
        event["text"] = str(text)
    append_event(path, event)
    return event_uuid


_transcript_write_lock = threading.RLock()

_WORKING_STATE_KEYS = (
    "key_info",
    "related_sop",
    "passed_sessions",
    "active_skill",
    "active_skill_allowed_tools",
    "in_plan_mode",
)


def _lightweight_handler_working(working):
    if not isinstance(working, dict):
        return {}
    out = {}
    for key in _WORKING_STATE_KEYS:
        if key in working:
            value = working.get(key)
            if isinstance(value, (str, int, float, bool)) or value is None:
                out[key] = copy.deepcopy(value)
    records = working.get("_loaded_skill_records")
    if isinstance(records, dict):
        cleaned = {}
        for name, record in records.items():
            if isinstance(record, dict):
                cleaned[str(name)] = {
                    key: copy.deepcopy(record[key])
                    for key in ("name", "description", "source", "path", "base_dir", "content_chars", "state")
                    if key in record
                }
        if cleaned:
            out["_loaded_skill_records"] = cleaned
    hashes = working.get("_loaded_skill_hashes")
    if isinstance(hashes, dict):
        out["_loaded_skill_hashes"] = {str(key): str(value) for key, value in hashes.items()}
    return out


def append_working_state(
    path,
    *,
    session_id,
    handler_working,
    last_tools="",
    last_usage_tokens=None,
    session_output_tokens=None,
    turn_id=None,
):
    event = {
        "version": 2,
        "type": "working_state",
        "session_id": session_id,
        "created_at": _now_iso(),
        "handler_working": _lightweight_handler_working(handler_working),
        "last_tools": str(last_tools or ""),
        "last_usage_tokens": copy.deepcopy(last_usage_tokens),
        "session_output_tokens": _as_int_or_none(session_output_tokens),
    }
    if turn_id is not None:
        event["turn_id"] = int(turn_id)
    append_event(path, event)
    return event


def append_turn_end(path, *, session_id, turn_id, first_uuid, last_uuid):
    append_event(path, {
        "version": 2,
        "type": "turn_end",
        "session_id": session_id,
        "turn_id": int(turn_id),
        "first_uuid": first_uuid,
        "last_uuid": last_uuid,
        "created_at": _now_iso(),
    })


def _event_uuid(prefix):
    return f"{prefix}-{uuid.uuid4().hex}"


def _last_message_uuid(path):
    for event in reversed(_transcript_events(path)):
        if event.get("version") == 2 and event.get("type") == "message":
            return event.get("uuid")
    return None


def append_compact_boundary(
    path,
    *,
    session_id,
    trigger,
    pre_tokens=0,
    post_tokens=0,
    duration_ms=0,
    messages_summarized=0,
    logical_parent_uuid=None,
    preserved_uuids=None,
    preserved_segment=None,
    summary_uuid=None,
    direction="up_to",
    pivot=None,
):
    """Append a compact boundary without copying the pre-compact history."""
    boundary_uuid = _event_uuid("b")
    preserved = [str(value) for value in (preserved_uuids or []) if str(value)]
    event = {
        "version": 2,
        "type": "compact_boundary",
        "session_id": session_id,
        "uuid": boundary_uuid,
        "parent_uuid": None,
        "logical_parent_uuid": logical_parent_uuid,
        "trigger": str(trigger or "manual"),
        "pre_tokens": int(pre_tokens or 0),
        "post_tokens": int(post_tokens or 0),
        "duration_ms": int(duration_ms or 0),
        "messages_summarized": int(messages_summarized or 0),
        "summary_uuid": summary_uuid,
        "compact_direction": str(direction or "up_to"),
        "compact_pivot": (int(pivot) if pivot is not None else None),
        "preserved_uuids": preserved,
        "created_at": _now_iso(),
    }
    if preserved_segment:
        event["preserved_segment"] = copy.deepcopy(preserved_segment)
    append_event(path, event)
    return boundary_uuid


def append_compact_summary(
    path,
    *,
    session_id,
    text,
    parent_uuid,
    turn_id=None,
    uuid_value=None,
):
    """Append the transcript-only summary owned by a compact boundary."""
    summary_uuid = str(uuid_value or _event_uuid("s"))
    append_event(path, {
        "version": 2,
        "type": "summary",
        "session_id": session_id,
        "uuid": summary_uuid,
        "parent_uuid": parent_uuid,
        "turn_id": None if turn_id is None else int(turn_id),
        "text": str(text or ""),
        "is_compact_summary": True,
        "visible_in_transcript_only": True,
        "created_at": _now_iso(),
    })
    return summary_uuid


def record_compact_v2(
    path,
    *,
    session_id,
    summary,
    trigger="manual",
    pre_tokens=0,
    post_tokens=0,
    duration_ms=0,
    messages_summarized=0,
    preserved_uuids=None,
    preserved_segment=None,
    turn_id=None,
    keep_recent_turns=1,
    working_state=None,
    direction="up_to",
    pivot=None,
):
    """Persist the CC-style boundary + summary pair for a v2 transcript."""
    if preserved_uuids is None:
        preserved_uuids, default_segment = compact_preserved_uuids(
            path, keep_recent_turns=keep_recent_turns
        )
        if preserved_segment is None:
            preserved_segment = default_segment
    summary_uuid = _event_uuid("s")
    boundary_uuid = append_compact_boundary(
        path,
        session_id=session_id,
        trigger=trigger,
        pre_tokens=pre_tokens,
        post_tokens=post_tokens,
        duration_ms=duration_ms,
        messages_summarized=messages_summarized,
        logical_parent_uuid=_last_message_uuid(path),
        preserved_uuids=preserved_uuids,
        preserved_segment=preserved_segment,
        summary_uuid=summary_uuid,
        direction=direction,
        pivot=pivot,
    )
    append_compact_summary(
        path,
        session_id=session_id,
        text=summary,
        parent_uuid=boundary_uuid,
        turn_id=turn_id,
        uuid_value=summary_uuid,
    )
    if isinstance(working_state, dict):
        append_working_state(
            path,
            session_id=session_id,
            handler_working=working_state.get("handler_working"),
            last_tools=working_state.get("last_tools") or "",
            last_usage_tokens=working_state.get("last_usage_tokens"),
            session_output_tokens=working_state.get("session_output_tokens"),
            turn_id=turn_id,
        )
    return boundary_uuid, summary_uuid


def _truncate_events_at_turn(events, keep_turn_id):
    """Return events on the current branch through keep_turn_id."""
    keep = max(0, int(keep_turn_id or 0))
    current = []
    for event in events or []:
        if not isinstance(event, dict) or event.get("version") != 2:
            continue
        if event.get("type") == "rewind":
            current = [
                item for item in current
                if item.get("type") != "message"
                or item.get("turn_id") is None
                or int(item.get("turn_id")) <= keep
            ]
            continue
        current.append(event)
    return current


def load_history_at_anchor(path, *, anchor_uuid, keep_turn_id=None):
    """Rebuild request history through an explicit v2 message anchor."""
    from genericagent.core.projection import build_backend_history

    events = _read_branch_events(path)
    current = _truncate_events_at_turn(events, keep_turn_id if keep_turn_id is not None else 0)
    anchor = str(anchor_uuid or "")
    if not anchor:
        return None
    found = any(
        event.get("type") == "message" and str(event.get("uuid") or "") == anchor
        for event in current
    )
    if not found:
        return None
    cut = []
    for event in current:
        cut.append(event)
        if event.get("type") == "message" and str(event.get("uuid") or "") == anchor:
            break
    return build_backend_history(cut)


def compact_preserved_uuids(path, *, keep_recent_turns=1):
    """Return UUID anchors for the most recent completed turn(s).

    Compact must not copy message bodies into the boundary. This helper keeps
    the newest human-led turn and its tool/assistant messages by UUID so the
    projection can recover an exact tool-pairing chain without guessing from
    backend history.
    """
    keep = max(0, int(keep_recent_turns or 0))
    events = [event for event in _transcript_events(path) if event.get("version") == 2]
    if keep == 0:
        return [], {}
    turn_ids = []
    for event in events:
        if event.get("type") != "message":
            continue
        origin = event.get("origin") or {}
        role = str(event.get("role") or "")
        if role == "user" and not (isinstance(origin, dict) and origin.get("kind") == "tool_result"):
            turn_id = event.get("turn_id")
            if turn_id is not None:
                turn_ids.append(int(turn_id))
    unique_ids = []
    for turn_id in turn_ids:
        if turn_id not in unique_ids:
            unique_ids.append(turn_id)
    selected_turns = set(unique_ids[-keep:])
    selected = []
    for event in events:
        if event.get("type") != "message":
            continue
        turn_id = event.get("turn_id")
        if turn_id is not None and int(turn_id) in selected_turns:
            uuid_value = str(event.get("uuid") or "")
            if uuid_value:
                selected.append(uuid_value)
    segment = {}
    if selected:
        segment = {"head_uuid": selected[0], "tail_uuid": selected[-1]}
    return selected, segment


def record_rewind_v2(
    path,
    *,
    session_id,
    keep_turn_id,
    anchor_uuid=None,
    head_uuid=None,
    tail_uuid=None,
    working_state=None,
):
    """Append an anchor-based rewind marker for a v2 transcript."""
    keep = max(0, int(keep_turn_id or 0))
    if anchor_uuid is None:
        anchor_uuid = _turn_boundary_uuid(path, keep)
    event = {
        "version": 2,
        "type": "rewind",
        "session_id": session_id,
        "uuid": _event_uuid("r"),
        "anchor_uuid": anchor_uuid,
        "keep_turn_id": keep,
        "head_uuid": head_uuid,
        "tail_uuid": tail_uuid,
        "created_at": _now_iso(),
    }
    if working_state is not None:
        event["working_state"] = copy.deepcopy(working_state)
    append_event(path, event)
    return event["uuid"]


def _turn_boundary_uuid(path, keep_turn_id):
    events = _transcript_events(path)
    latest_boundary = None
    candidate = None
    for event in events:
        if event.get("version") != 2:
            continue
        if event.get("type") == "compact_boundary":
            latest_boundary = event
        if event.get("type") == "message":
            turn_id = event.get("turn_id")
            if turn_id is not None and int(turn_id) <= keep_turn_id:
                candidate = event.get("uuid") or candidate
    if candidate:
        return candidate
    return (latest_boundary or {}).get("uuid")


def _v2_delta_from_history(before, after, *, fallback_text=None):
    after = list(after or [])
    if isinstance(before, int):
        start = max(0, min(before, len(after)))
        return copy.deepcopy(after[start:])
    before = list(before or [])
    overlap = min(len(before), len(after))
    while overlap > 0 and before[-overlap:] != after[:overlap]:
        overlap -= 1
    if overlap:
        return copy.deepcopy(after[overlap:])
    if after and not before:
        return copy.deepcopy(after)
    if fallback_text:
        return [{"role": "user", "content": [{"type": "text", "text": str(fallback_text)}]}]
    return []


def record_workflow_event(path, *, session_id, run_id, event_type, artifact_dir, result_ref=None, error=None):
    event = {
        "version": _detect_session_version(path),
        "type": event_type,
        "session_id": session_id,
        "created_at": _now_iso(),
        "run_id": run_id,
        "artifact_dir": artifact_dir,
    }
    if result_ref is not None:
        event["result_ref"] = result_ref
    if error is not None:
        event["error"] = error
    append_event(path, event)


def record_goal_status(
    path,
    *,
    session_id,
    met,
    failed=False,
    condition,
    reason="",
    iterations=0,
    duration_ms=None,
    tokens=None,
    sentinel=False,
):
    """Append a goal_status event (CC m0459 ``Met`` / m1556 sentinel).

    Sentinel events only mark a set/clear transition and are not surfaced by
    the UI; ``met`` still records whether the goal was met when it was cleared.
    Regular evaluation results use ``sentinel=False``.
    """
    event = {
        "version": _detect_session_version(path),
        "type": "goal_status",
        "session_id": session_id,
        "created_at": _now_iso(),
        "met": bool(met),
        "failed": bool(failed),
        "condition": str(condition or ""),
        "reason": str(reason or ""),
        "iterations": int(iterations or 0),
        "sentinel": bool(sentinel),
    }
    if duration_ms is not None:
        event["duration_ms"] = int(duration_ms)
    if tokens is not None:
        event["tokens"] = int(tokens)
    append_event(path, event)
    return event


def record_active_goal(path, *, session_id, goal):
    """Append an active_goal snapshot event (goal set / changed / cleared).

    ``goal`` is an ActiveGoal-like object or a plain dict; ``None`` records a
    clear. Phase 1 emits these on transitions; the reader ignores them for
    history projection (see ``load_v2``).
    """
    version = _detect_session_version(path)
    if goal is None:
        payload = None
    elif isinstance(goal, dict):
        payload = dict(goal)
    else:
        payload = {
            "condition": getattr(goal, "condition", ""),
            "iterations": int(getattr(goal, "iterations", 0) or 0),
            "set_at": getattr(goal, "set_at", None),
            "origin": getattr(goal, "origin", "user"),
            "tokens_at_start": int(getattr(goal, "tokens_at_start", 0) or 0),
            "last_reason": getattr(goal, "last_reason", None),
        }
    event = {
        "version": version,
        "type": "active_goal",
        "session_id": session_id,
        "created_at": _now_iso(),
        "goal": payload,
    }
    append_event(path, event)
    return event


def _history_equal(left, right):
    return (left or []) == (right or [])


def _find_turn_count_for_backend_history(turns, backend_history):
    if not backend_history:
        return 0
    for idx in range(len(turns) - 1, -1, -1):
        if _history_equal(turns[idx].backend_history_after, backend_history):
            return idx + 1
    return None


def _append_loaded_turn(turns, ui_messages, turn):
    turns.append(turn)
    if turn.user_text.strip():
        ui_messages.append({"role": "user", "content": turn.user_text})
    if turn.assistant_text.strip():
        ui_messages.append({"role": "assistant", "content": turn.assistant_text})


def _truncate_loaded_turns(turns, ui_messages, keep_turns):
    keep = max(0, min(int(keep_turns or 0), len(turns)))
    del turns[keep:]
    keep_messages = 0
    for turn in turns:
        if turn.user_text.strip():
            keep_messages += 1
        if turn.assistant_text.strip():
            keep_messages += 1
    del ui_messages[keep_messages:]


def load_v1_readonly(path):
    p = Path(path)
    warnings = []
    session_id = ""
    turns = []
    ui_messages = []
    backend_history = []
    last_seq = 0
    if not p.exists():
        raise FileNotFoundError(str(path))
    for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except Exception as exc:
            warnings.append(f"line {lineno}: {exc}")
            continue
        if not isinstance(event, dict) or event.get("version") != 1:
            warnings.append(f"line {lineno}: unsupported v1 event")
            continue
        session_id = event.get("session_id") or session_id
        seq = event.get("seq")
        if isinstance(seq, int) and seq > last_seq:
            last_seq = seq
        if event.get("type") == "turn":
            turn = TranscriptTurn(
                turn_id=int(event.get("turn_id") or len(turns) + 1),
                user_text=str(event.get("user_text") or ""),
                assistant_text=str(event.get("assistant_text") or ""),
                backend_history_before=copy.deepcopy(event.get("backend_history_before") or []),
                backend_history_after=copy.deepcopy(event.get("backend_history_after") or []),
            )
            keep_turns = None
            if backend_history:
                keep_turns = _find_turn_count_for_backend_history(turns, turn.backend_history_before)
            if keep_turns is not None and keep_turns < len(turns):
                _truncate_loaded_turns(turns, ui_messages, keep_turns)
            _append_loaded_turn(turns, ui_messages, turn)
            backend_history = copy.deepcopy(turn.backend_history_after)
        elif event.get("type") == "compact":
            backend_history = copy.deepcopy(event.get("backend_history_after") or [])
        elif event.get("type") == "rewind":
            keep_turns = int(event.get("keep_turns") or 0)
            _truncate_loaded_turns(turns, ui_messages, keep_turns)
            backend_history = copy.deepcopy(event.get("backend_history_after") or [])
    preview = next((t.user_text.strip() for t in turns if t.user_text.strip()), "")
    stat = p.stat()
    return LoadedSession(
        path=str(p),
        session_id=session_id or p.stem,
        mtime=stat.st_mtime,
        preview=preview,
        rounds=len(turns),
        ui_messages=ui_messages,
        backend_history=backend_history,
        turns=turns,
        warnings=warnings,
        last_seq=last_seq,
        resumed_from_v1=True,
        branch_rounds=len(turns),
        identity=_identity_from_events(_transcript_events(p)),
    )


def _v2_read_events(path):
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(str(path))
    events, warnings = [], []
    session_id, last_seq = "", 0
    for lineno, line in _iter_transcript_events(p):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except Exception as exc:
            warnings.append(f"line {lineno}: {exc}")
            continue
        if not isinstance(event, dict):
            warnings.append(f"line {lineno}: non-object event")
            continue
        session_id = event.get("session_id") or session_id
        seq = event.get("seq")
        if isinstance(seq, int) and seq > last_seq:
            last_seq = seq
        events.append(event)
    return p, events, session_id, warnings, last_seq


_SESSION_VERSION_CACHE: dict[tuple[str, int], int] = {}


def _detect_session_version(path):
    p = Path(path)
    try:
        st = p.stat()
    except FileNotFoundError:
        raise FileNotFoundError(str(path))
    if st.st_size > 0:
        ckey = (str(p), st.st_ino)
        cached = _SESSION_VERSION_CACHE.get(ckey)
        if cached is not None:
            return cached
    with p.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except Exception:
                continue
            if isinstance(event, dict):
                version = event.get("version")
                ver = int(version) if isinstance(version, int) else 1
                if st.st_size > 0:
                    _SESSION_VERSION_CACHE[(str(p), st.st_ino)] = ver
                return ver
    return 1


def _iter_transcript_events(path):
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(str(path))
    with p.open("r", encoding="utf-8", errors="replace") as fh:
        for lineno, line in enumerate(fh, 1):
            yield lineno, line


def _transcript_events(path):
    events = []
    for _, line in _iter_transcript_events(path):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except Exception:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _load_v1_source_state(branch_events):
    """Replay immutable v1 source events into turns and backend history."""
    turns = []
    backend_history = []
    for event in branch_events:
        if event.get("version") != 1:
            continue
        kind = event.get("type")
        if kind == "turn":
            turn = TranscriptTurn(
                turn_id=int(event.get("turn_id") or len(turns) + 1),
                user_text=str(event.get("user_text") or ""),
                assistant_text=str(event.get("assistant_text") or ""),
                backend_history_before=copy.deepcopy(event.get("backend_history_before") or []),
                backend_history_after=copy.deepcopy(event.get("backend_history_after") or []),
            )
            keep = None
            if backend_history:
                keep = _find_turn_count_for_backend_history(turns, turn.backend_history_before)
            if keep is not None and keep < len(turns):
                del turns[keep:]
            turns.append(turn)
            backend_history = copy.deepcopy(turn.backend_history_after)
        elif kind == "compact":
            turns = []
            backend_history = copy.deepcopy(event.get("backend_history_after") or [])
        elif kind == "rewind":
            keep = max(0, min(int(event.get("keep_turns") or 0), len(turns)))
            del turns[keep:]
            backend_history = copy.deepcopy(event.get("backend_history_after") or [])
    return turns, backend_history


def _turns_to_ui_messages(turns):
    messages = []
    for turn in turns:
        if turn.user_text:
            messages.append({"role": "user", "content": turn.user_text})
        if turn.assistant_text:
            messages.append({"role": "assistant", "content": turn.assistant_text})
    return messages


def _read_branch_events(path, *, _seen=None):
    """Return source history followed by this branch's append-only events.

    A v1 source contributes all v1 events. A v2 source contributes its own
    history, then the branch marker selects its target. ``resumed_from`` is a
    topology marker, not a projected message, so it is omitted from the result.
    """
    p = Path(path).resolve()
    seen = set() if _seen is None else _seen
    if p in seen:
        return []
    seen.add(p)
    events = _transcript_events(p)
    if _detect_session_version(p) == 1:
        return events

    result = []
    for event in events:
        if event.get("type") == "resumed_from":
            source = str(event.get("source_path") or "").strip()
            if not source:
                continue
            source_path = Path(source)
            if not source_path.is_absolute():
                source_path = p.parent / source_path
            if not source_path.exists():
                continue
            result.extend(_read_branch_events(source_path, _seen=seen))
            continue
        result.append(event)
    return result


def _message_origin(role, blocks):
    if role == "assistant":
        return {"kind": "assistant"}
    if any(
        isinstance(block, dict) and block.get("type") == "tool_result"
        for block in blocks or []
    ):
        return {"kind": "tool_result"}
    return {"kind": "human"}


def _identity_from_events(events):
    for event in events or ():
        if event.get("type") != "session_start":
            continue
        values = {
            key: event.get(key)
            for key in ("original_cwd", "project_root", "launch_cwd", "project_key", "data_root", "layout")
            if event.get(key) is not None
        }
        return SessionIdentity(**values) if values else None
    return None


def load_v2(path):
    p, events, session_id, warnings, last_seq = _v2_read_events(path)
    branch_events = _read_branch_events(path)
    seen = set()
    turns = {}
    turn_order = []
    messages = []
    accepted_messages = []
    excluded_turns = set()
    summary = ""
    summary_uuid = ""
    working_state = None
    working_states = {}
    last_message_uuid = ""
    latest_active_goal = None
    terminal_goal = None
    latest_goal_status = None
    compact_history = None
    rewind_history = None

    for event in events:
        if event.get("version") != 2:
            warnings.append(f"v2 transcript contains non-v2 event: {event.get('type')}")
            continue
        kind = event.get("type")
        if kind == "message":
            event_uuid = str(event.get("uuid") or "")
            if not event_uuid:
                warnings.append("message without uuid")
                continue
            if event_uuid in seen:
                continue
            seen.add(event_uuid)
            turn_id = event.get("turn_id")
            if turn_id is not None and int(turn_id) in excluded_turns:
                continue
            # uuid first-wins applies to both the API projection and the UI/turn
            # reconstruction.  Keep the accepted event in a side list so a
            # duplicate cannot overwrite display text later.
            accepted_messages.append(event)
            messages.append(_message_from_v2_event(event))
            last_message_uuid = event_uuid
        elif kind == "turn_end":
            turn_id = int(event.get("turn_id") or len(turn_order) + 1)
            if turn_id not in turns:
                turns[turn_id] = {
                    "turn_id": turn_id,
                    "first_uuid": event.get("first_uuid"),
                    "last_uuid": event.get("last_uuid"),
                }
                turn_order.append(turn_id)
            else:
                turns[turn_id]["first_uuid"] = event.get("first_uuid") or turns[turn_id]["first_uuid"]
                turns[turn_id]["last_uuid"] = event.get("last_uuid") or turns[turn_id]["last_uuid"]
        elif kind == "summary":
            summary = str(event.get("text") or "")
            summary_uuid = str(event.get("uuid") or "")
        elif kind == "compact_boundary":
            # The boundary is a physical root. Its summary and preserved UUIDs
            # are projected from the canonical event stream; never from a
            # copied backend_history snapshot.
            excluded_turns.clear()
            turn_order = []
            turns.clear()
            messages = []
            compact_history = None
            rewind_history = None
        elif kind == "compact":
            # Legacy v2 compatibility: older writers stored a full post-compact
            # history. New writers use compact_boundary + summary.
            compact_history = copy.deepcopy(event.get("backend_history_after") or [])
            rewind_history = None
            excluded_turns.clear()
            turn_order = []
            turns.clear()
            messages = []
        elif kind == "rewind":
            keep = int(event.get("keep_turn_id") or event.get("keep_turns") or 0)
            excluded_turns.update(tid for tid in list(turns) if tid > keep)
            turn_order = [tid for tid in turn_order if tid <= keep]
            rewind_history = copy.deepcopy(event.get("backend_history_after") or []) or None
            compact_history = None
            rewind_state = event.get("working_state")
            if isinstance(rewind_state, dict):
                working_state = copy.deepcopy(rewind_state)
        elif kind == "working_state":
            working_state = copy.deepcopy(event)
            state_turn = event.get("turn_id")
            if state_turn is not None:
                working_states[int(state_turn)] = copy.deepcopy(event)
        elif kind == "active_goal":
            payload = event.get("goal")
            if isinstance(payload, dict):
                latest_active_goal = copy.deepcopy(payload)
                # A (re)set goal supersedes any prior terminal badge.
                terminal_goal = None
            else:
                latest_active_goal = None
        elif kind == "goal_status":
            latest_goal_status = copy.deepcopy(event)
            # Only met/failed (non-sentinel) transitions leave a terminal badge.
            if not event.get("sentinel") and (event.get("met") or event.get("failed")):
                terminal_goal = {
                    "met": bool(event.get("met")),
                    "failed": bool(event.get("failed")),
                    "condition": str(event.get("condition") or ""),
                    "reason": str(event.get("reason") or ""),
                    "iterations": int(event.get("iterations") or 0),
                    "tokens": event.get("tokens"),
                    "duration_ms": event.get("duration_ms"),
                }
        elif kind in {"session_start", "resumed_from", "workflow_started", "workflow_completed", "workflow_failed"}:
            continue
        else:
            warnings.append(f"unsupported v2 event: {kind}")

    turn_text = {}
    turn_tools = {}
    # turn_id -> [steering prompt, ...] 用户在该回合进行中插的话。它们不是内容块，
    # 只在某个 later message 的文本里以包裹形式活着（见 _collect_steering_prompts）。
    turn_steering = {}
    for event in accepted_messages:
        turn_id = event.get("turn_id")
        if turn_id is None or int(turn_id) in excluded_turns:
            continue
        role = str(event.get("role") or "")
        origin = event.get("origin") or {}
        # Tool calls/results are collected for every message of the turn, whatever
        # its role: an assistant message carries the `tool_use` blocks and the
        # following user (origin.kind == "tool_result") message carries the outputs.
        uses, results = _tool_blocks_from_message(event)
        if uses or results:
            bucket = turn_tools.setdefault(int(turn_id), {"uses": [], "results": []})
            bucket["uses"].extend(uses)
            bucket["results"].extend(results)
        # Reasoning rides alongside prose and tools for the same reason: the text
        # projection cannot carry it, so it has to be collected separately.
        thoughts = _thinking_blocks_from_message(event)
        if thoughts:
            turn_tools.setdefault(int(turn_id), {"uses": [], "results": []}).setdefault("thinking", []).extend(thoughts)
        # Ordered projection. Same messages, one flat list, so the UI can replay the
        # turn exactly as it happened instead of grouping by type.
        #
        # The human prompt is excluded: it is already `user_text`, and re-emitting it
        # as the turn's first block would draw the question twice (once from the
        # user message, once from the assistant block list).
        is_human_prompt = role == "user" and not (
            isinstance(origin, dict) and origin.get("kind") == "tool_result"
        )
        if not is_human_prompt:
            ordered = _ordered_blocks_from_message(event)
            if isinstance(origin, dict) and origin.get("kind") == "tool_result":
                # A steering message leaves no human `message` event: the queue renders
                # it into the *next* request as a wrapped block, which lands inside a
                # later message's text. Recover the user's own words here or a resumed
                # turn shows the answer to a question that is nowhere on screen.
                _collect_steering_prompts(event, turn_steering, int(turn_id))
                # A tool_result message also carries the model-facing working-memory
                # preamble as a `text` block. That injection is prompt plumbing, not
                # something the model said, so it must not appear in the transcript —
                # and it is already inside the auxiliary text feed that every turn
                # repeats, so drawing it would bury the real output.
                ordered = [block for block in ordered if block.get("kind") != "text"]
            if ordered:
                turn_tools.setdefault(int(turn_id), {"uses": [], "results": []}).setdefault("blocks", []).extend(ordered)
        if role == "user" and not (isinstance(origin, dict) and origin.get("kind") == "tool_result"):
            value = str(event.get("text") or _message_text_from_blocks(event.get("blocks")))
            # A wrapped mid-turn prompt is prompt plumbing, not a human message. If it
            # ever lands in a human event, strip it — `_collect_steering_prompts` has
            # already turned it into its own row.
            value = _strip_steering_wrappers(value)
            if value:
                # Join, don't overwrite — same defect the assistant branch below had.
                # A turn can carry several human messages: the original prompt plus any
                # "steering" message the user typed while the turn was running. Those
                # are separate `message` events with `origin.kind == "human"`, so
                # assignment kept only the LAST one and the original question vanished
                # from a resumed session ("the agent answered, but my question is gone").
                bucket = turn_text.setdefault(int(turn_id), {})
                prior = bucket.get("user_text") or ""
                bucket["user_text"] = (prior + chr(10) + value) if prior else value
        elif role == "assistant":
            value = str(event.get("text") or _message_text_from_blocks(event.get("blocks")))
            if value:
                # Join, don't overwrite. A multi-step turn is one assistant message
                # per step, so assignment kept only the LAST step's prose and the
                # earlier steps silently vanished from a resumed session.
                bucket = turn_text.setdefault(int(turn_id), {})
                prior = bucket.get("assistant_text") or ""
                bucket["assistant_text"] = (prior + chr(10) + value) if prior else value

    loaded_turns, ui_messages = [], []
    for turn_id in turn_order:
        raw = turns[turn_id]
        text = turn_text.get(turn_id) or {}
        tools = turn_tools.get(turn_id) or {}
        item = TranscriptTurn(
            turn_id=turn_id,
            user_text=str(text.get("user_text") or ""),
            assistant_text=str(text.get("assistant_text") or ""),
            backend_history_before=[],
            backend_history_after=[],
            anchor_uuid=str(raw.get('last_uuid') or ''),
            first_uuid=str(raw.get('first_uuid') or ''),
            last_uuid=str(raw.get('last_uuid') or ''),
            tool_uses=list(tools.get("uses") or []),
            tool_results=list(tools.get("results") or []),
            thinking=list(tools.get("thinking") or []),
            blocks=list(tools.get("blocks") or []),
            steering=list(turn_steering.get(turn_id) or []),
        )
        loaded_turns.append(item)
        if item.user_text:
            ui_messages.append({"role": "user", "content": item.user_text})
        if item.assistant_text:
            ui_messages.append({"role": "assistant", "content": item.assistant_text})

    if rewind_history is not None:
        messages = copy.deepcopy(rewind_history)
    elif compact_history is not None:
        messages = copy.deepcopy(compact_history)
    else:
        from genericagent.core.projection import build_backend_history
        source_turns, source_history = _load_v1_source_state(branch_events)
        messages = build_backend_history(
            [event for event in branch_events if event.get("version") == 2]
        )
        if source_history:
            messages = copy.deepcopy(source_history) + copy.deepcopy(messages)

    source_turns, _ = _load_v1_source_state(branch_events)
    local_rounds = len(loaded_turns)
    if source_turns:
        merged = []
        for index, turn in enumerate(source_turns + loaded_turns, 1):
            merged.append(TranscriptTurn(
                turn_id=index,
                user_text=turn.user_text,
                assistant_text=turn.assistant_text,
                backend_history_before=turn.backend_history_before,
                backend_history_after=turn.backend_history_after,
                anchor_uuid=str(getattr(turn, "anchor_uuid", "") or ""),
                first_uuid=str(getattr(turn, "first_uuid", "") or ""),
                last_uuid=str(getattr(turn, "last_uuid", "") or ""),
                tool_uses=list(getattr(turn, "tool_uses", []) or []),
                tool_results=list(getattr(turn, "tool_results", []) or []),
                thinking=list(getattr(turn, "thinking", []) or []),
                blocks=list(getattr(turn, "blocks", []) or []),
                steering=list(getattr(turn, "steering", []) or []),
            ))
        loaded_turns = merged
        ui_messages = _turns_to_ui_messages(loaded_turns)
    preview = next((turn.user_text.strip() for turn in loaded_turns if turn.user_text.strip()), "")
    stat = p.stat()
    return LoadedSession(
        path=str(p),
        session_id=session_id or p.stem,
        mtime=stat.st_mtime,
        preview=preview,
        rounds=len(loaded_turns),
        ui_messages=ui_messages,
        backend_history=copy.deepcopy(messages),
        turns=loaded_turns,
        warnings=warnings,
        last_seq=last_seq,
        last_message_uuid=last_message_uuid,
        events=copy.deepcopy(events),
        branch_rounds=local_rounds,
        working_state=copy.deepcopy(working_state),
        working_states=copy.deepcopy(working_states),
        identity=_identity_from_events(events),
        active_goal=copy.deepcopy(latest_active_goal),
        terminal_goal=copy.deepcopy(terminal_goal),
        pending_goal_condition=_pending_goal_condition(latest_goal_status, latest_active_goal),
    )


def _pending_goal_condition(latest_goal_status, latest_active_goal):
    """CC ``yLt(messages)`` equivalent: is a goal still pending on resume?

    Looks at the single most recent ``goal_status`` event. If it is met or
    failed the goal is resolved (None). Otherwise it is pending and we return
    its condition. A cleared goal writes a ``met:true`` sentinel so it resolves
    too (never resurrected). Falls back to the latest ``active_goal`` snapshot
    when a transcript predates goal_status events.
    """
    event = latest_goal_status
    if isinstance(event, dict):
        if event.get("met") or event.get("failed"):
            return None
        condition = str(event.get("condition") or "").strip()
        return condition or None
    if isinstance(latest_active_goal, dict):
        condition = str(latest_active_goal.get("condition") or "").strip()
        return condition or None
    return None


def load_session(path):
    if _detect_session_version(path) == 2:
        return load_v2(path)
    return load_v1_readonly(path)


def _listing_cache_path(base):
    return str(base / ".listing_cache.json")


def _scan_session_summary(path, stat):
    """Scan one transcript for the listing fields only (no deep copies).

    Mirrors ``load_session``'s turn bookkeeping exactly -- inferred rewinds
    (``backend_history_before`` matching an earlier ``backend_history_after``),
    explicit ``rewind`` events and ``compact`` events truncate identically -- so
    ``preview``/``rounds``/``last_seq`` agree with a full load.
    """
    p = Path(path)
    session_id = ""
    last_seq = 0
    agent_kind = ""
    parent_session_id = ""
    turns = []            # (user_text, backend_history_after)
    backend_after = None
    version = _detect_session_version(p)
    branch_events = _read_branch_events(p) if version == 2 else _transcript_events(p)
    if version == 2:
        source_turns, _ = _load_v1_source_state(branch_events)
        turns.extend((turn.user_text, 0) for turn in source_turns)
    for event in branch_events:
        if not isinstance(event, dict) or event.get("version") != version:
            continue
        if version == 2:
            kind = event.get("type")
            session_id = event.get("session_id") or session_id
            seq = event.get("seq")
            if isinstance(seq, int) and seq > last_seq:
                last_seq = seq
            if kind == "session_start":
                agent_kind = event.get("agent_kind") or agent_kind
                parent_session_id = event.get("parent_session_id") or parent_session_id
            if kind == "message":
                turn_id = event.get("turn_id")
                role = event.get("role")
                origin = event.get("origin") or {}
                if turn_id is not None and role == "user" and not (
                    isinstance(origin, dict) and origin.get("kind") == "tool_result"
                ):
                    text_value = str(event.get("text") or _message_text_from_blocks(event.get("blocks")))
                    if text_value:
                        turns.append((text_value, turn_id))
            elif kind == "compact_boundary":
                turns = []
                backend_after = None
            elif kind == "compact":
                turns = []
                backend_after = event.get("backend_history_after") or []
            elif kind == "rewind":
                keep = int(event.get("keep_turn_id") or 0)
                turns = [
                    item for item in turns
                    if item[1] == 0 or int(item[1]) <= keep
                ]
            continue
        session_id = event.get("session_id") or session_id
        seq = event.get("seq")
        if isinstance(seq, int) and seq > last_seq:
            last_seq = seq
        kind = event.get("type")
        if kind == "session_start":
            agent_kind = event.get("agent_kind") or agent_kind
            parent_session_id = event.get("parent_session_id") or parent_session_id
        if kind == "turn":
            before = event.get("backend_history_before") or []
            after = event.get("backend_history_after") or []
            keep = None
            if backend_after:
                for idx in range(len(turns) - 1, -1, -1):
                    if turns[idx][1] == before:
                        keep = idx + 1
                        break
            if keep is not None and keep < len(turns):
                del turns[keep:]
            turns.append((str(event.get("user_text") or ""), after))
            backend_after = after
        elif kind == "compact":
            backend_after = event.get("backend_history_after") or []
        elif kind == "rewind":
            keep = max(0, min(int(event.get("keep_turns") or 0), len(turns)))
            del turns[keep:]
            backend_after = event.get("backend_history_after") or []
    preview = next((text.strip() for text, _ in turns if text.strip()), "")
    return {
        "mtime": stat.st_mtime,
        "size": stat.st_size,
        "session_id": session_id or p.stem,
        "preview": preview,
        "rounds": len(turns),
        "last_seq": last_seq,
        "agent_kind": agent_kind,
        "parent_session_id": parent_session_id,
        "user_texts": [text.strip() for text, _ in turns if text.strip()],
    }


def project_session_root(project_root=None, data_root=None, *, roots=None) -> Path:
    """Return ``PROJECT_DATA_DIR`` for new project-scoped transcripts."""
    if roots is None:
        roots = paths.project_roots(project=project_root, data_root=data_root)
    return roots.project_data_dir


def looks_like_child_session(entry):
    """True when a scanned transcript was written by a spawned agent, not the user.

    Two proofs, in order of strength:

    * ``agent_kind == "subagent"`` -- written by ``create_session`` for a child
      that inherited ``GA_PARENT_SESSION_ID`` (all new children);
    * the first user turn starts with the team protocol preamble -- children
      created before the marker existed. Only the *first* turn counts: a user
      is free to type the phrase later.

    A file that matches neither is treated as the user's. Hiding a real
    conversation is worse than showing an old child transcript, so this never
    guesses from filenames or mtimes.
    """
    if str(entry.get("agent_kind") or "").lower() == "subagent":
        return True
    preview = str(entry.get("preview") or "")
    return preview.startswith(TEAM_TASK_PROTOCOL_PREAMBLE)


def list_sessions(root=None, exclude_session_id=None, include_empty=False, include_subagents=False):
    """Summaries of ``session_*.jsonl`` under ``root``, newest-first.

    Each file is scanned once per (mtime, size) and the summary is cached next to
    it (``.listing_cache.json``); unchanged files are never re-parsed.

    ``include_subagents=True`` also returns child transcripts (teammates,
    process-backed subagents). They are excluded by default because /resume is
    the user's conversation list, and a child's transcript reads like the user
    had typed the task protocol themselves.
    """
    base = _root(root)
    if not base.exists():
        return []
    cached = listing_cache.load(_listing_cache_path(base))
    entries = {}
    changed = False
    out = []
    for p in base.glob("session_*.jsonl"):
        try:
            stat = p.stat()
        except OSError:
            continue
        key = str(p)
        entry = cached.get(key)
        if not listing_cache.is_fresh(entry, stat):
            try:
                entry = _scan_session_summary(p, stat)
            except Exception:
                continue
            changed = True
        entries[key] = entry
        if not include_subagents and looks_like_child_session(entry):
            continue
        if exclude_session_id and entry.get("session_id") == exclude_session_id:
            continue
        rounds = int(entry.get("rounds") or 0)
        if not include_empty and rounds <= 0:
            continue
        out.append(SessionSummary(
            path=key,
            session_id=entry.get("session_id") or Path(key).stem,
            mtime=stat.st_mtime,
            preview=entry.get("preview") or "",
            rounds=rounds,
            last_seq=int(entry.get("last_seq") or 0),
            user_texts=list(entry.get("user_texts") or []),
        ))
    # 只有真的重扫过、或缓存里有多余条目（文件被删/改名）时才落盘：整表深比较本身
    # 就要上百毫秒，而命中缓存时每个条目按定义都完全相同。
    if changed or len(entries) != len(cached):
        listing_cache.save(_listing_cache_path(base), entries)
    # Sort newest-first. mtime is the primary key so genuinely newer files win.
    # last_seq breaks mtime ties by true write order (coarse-resolution clocks
    # can collapse rapid appends to the same mtime), and session_id is a final
    # deterministic tiebreaker for legacy files that predate the seq field.
    out.sort(key=lambda item: (item.mtime, item.last_seq, item.session_id), reverse=True)
    return out


def restore_agent_session(agent, path):
    loaded = load_session(path)
    try:
        agent.abort()
    except Exception:
        pass
    backend = getattr(getattr(agent, "llmclient", None), "backend", None)
    if backend is not None and hasattr(backend, "history"):
        backend.history = copy.deepcopy(loaded.backend_history)
    if hasattr(agent, "history"):
        agent.history = []
    client = getattr(agent, "llmclient", None)
    if client is not None and hasattr(client, "last_tools"):
        client.last_tools = ""
    state = loaded.working_state or {}
    if client is not None:
        if hasattr(client, "last_tools") and state.get("last_tools") is not None:
            client.last_tools = str(state.get("last_tools") or "")
        usage = state.get("last_usage_tokens")
        backend_for_state = getattr(client, "backend", None)
        if isinstance(usage, dict) and backend_for_state is not None:
            backend_for_state.last_usage_tokens = copy.deepcopy(usage)
        stored_output = state.get("session_output_tokens")
        if backend_for_state is not None and stored_output is not None:
            try:
                backend_for_state.session_output_tokens = int(stored_output)
            except (TypeError, ValueError):
                pass
    if hasattr(agent, "handler"):
        agent.handler = None
    agent._resumed_working_state = copy.deepcopy(state) if isinstance(state, dict) else None
    agent.session_id = loaded.session_id
    agent.session_path = loaded.path
    agent.session_turn_id = int(loaded.branch_rounds or loaded.rounds)
    agent._resumed_from_v1 = bool(loaded.resumed_from_v1)
    if loaded.identity is not None:
        agent.original_cwd = loaded.identity.original_cwd
        agent.project_root = loaded.identity.project_root
        agent.launch_cwd = loaded.identity.launch_cwd
        agent.project_key = loaded.identity.project_key
        agent.data_root = loaded.identity.data_root
        roots = paths.project_roots(
            project=loaded.identity.project_root,
            data_root=loaded.identity.data_root,
        )
        agent.project_data_dir = str(roots.project_data_dir)
        agent.tool_cwd = str(roots.project_root)
    _restore_goal_state(agent, loaded)
    return RestoreResult(
        ok=True,
        message=f"已恢复 {loaded.rounds} 轮结构化会话（{Path(path).name}）",
        session=loaded,
    )


def _restore_goal_state(agent, loaded):
    """Re-arm a pending goal on session resume (CC ``BJn`` port).

    Mirrors Claude Code 2.83 resume behaviour (m1585 ``BJn``):

    * the source is ``loaded.pending_goal_condition`` (CC ``yLt``: the latest
      goal_status is still unresolved), NOT "restore the old panel verbatim";
    * a hooks/trust gate runs first -- when hooks are disabled the goal cannot
      be enforced, so it is NOT restored (CC ``_Lt`` ``hooks_gate``);
    * on restore the goal is **re-armed fresh**: ``iterations=0``,
      ``set_at=now``, ``tokens_at_start=current cumulative``, ``origin=restored``.

    A resolved (met/failed) goal leaves a one-shot badge via
    ``_pending_terminal_goal`` without re-arming the hook. Any failure here must
    never abort the resume.
    """
    try:
        from genericagent.core import goal as goal_core
    except Exception:
        return

    condition = str(getattr(loaded, "pending_goal_condition", None) or "").strip()
    if not condition:
        # Nothing pending: optionally surface a terminal badge, never re-arm.
        terminal = getattr(loaded, "terminal_goal", None)
        if isinstance(terminal, dict) and (terminal.get("met") or terminal.get("failed")):
            agent._pending_terminal_goal = dict(terminal)
        return

    # CC hooks/trust gate: without hooks the Stop evaluator cannot run, so a
    # restored goal would be dead weight. Skip restore (goal is dropped).
    if hooks_disabled_for_restore():
        return

    try:
        current_tokens = _session_output_tokens(agent)
        goal = goal_core.ActiveGoal(
            condition=condition,
            iterations=0,
            origin=goal_core.ORIGIN_RESTORED,
            tokens_at_start=current_tokens,
        )
        agent.active_goal = goal
        # Reset the metadata diff so the bridge re-pushes the restored card.
        agent._last_goal_metadata = None
        try:
            from genericagent.core import goal_evaluator
            goal_evaluator.register_goal_hook(agent, condition)
        except Exception:
            pass
    except Exception:
        return


def hooks_disabled_for_restore(env=None):
    """True when hooks are globally disabled (CC ``_Lt`` hooks_gate)."""
    source = os.environ if env is None else env
    raw = str(source.get("GA_HOOKS_DISABLED") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _session_output_tokens(agent):
    backend = getattr(getattr(agent, "llmclient", None), "backend", None)
    value = getattr(backend, "session_output_tokens", None)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def identity_from_environment(env=None):
    source = os.environ if env is None else env
    project_root = str(source.get("GA_PROJECT_ROOT") or "").strip()
    if not project_root:
        return None
    from genericagent import paths
    roots = paths.project_roots(project=project_root, data_root=source.get("GA_DATA_DIR") or None)
    explicit_key = str(source.get("GA_PROJECT_KEY") or "").strip()
    if explicit_key and explicit_key != roots.project_key:
        raise ValueError("project_identity_mismatch: GA_PROJECT_KEY does not match GA_PROJECT_ROOT")
    explicit_data = str(source.get("GA_PROJECT_DATA_DIR") or "").strip()
    if explicit_data and Path(explicit_data).expanduser().resolve(strict=False) != roots.project_data_dir:
        raise ValueError("project_identity_mismatch: GA_PROJECT_DATA_DIR does not match project identity")
    launch = str(source.get("GA_LAUNCH_CWD") or source.get("GA_ORIGINAL_CWD") or roots.project_root)
    original = str(source.get("GA_ORIGINAL_CWD") or launch)
    identity = {
        "original_cwd": original,
        "project_root": str(roots.project_root),
        "launch_cwd": launch,
        "project_key": roots.project_key,
        "data_root": str(roots.data_root),
        "layout": "project-v1",
    }
    # A spawned child inherits GA_PARENT_SESSION_ID from SubagentManager. That
    # single fact is what keeps its transcript out of the user's /resume list:
    # it names the parent the child belongs to, and GA_SESSION_DATA_DIR is the
    # parent's subagent bus directory (``<session>/subagents``).
    parent_session = str(source.get("GA_PARENT_SESSION_ID") or "").strip()
    if parent_session:
        identity["parent_session_id"] = parent_session
        identity["agent_kind"] = "subagent"
        session_data = str(source.get("GA_SESSION_DATA_DIR") or "").strip()
        if session_data:
            identity["session_data_dir"] = session_data
    return identity


def subagent_session_root(identity):
    """Root directory for a spawned child's own transcript, or None for a user session.

    CC keeps agent transcripts under ``<projectDir>/<sessionId>/subagents/``
    (m0279 ``lht()``) and the session picker enumerates only top-level
    ``*.jsonl`` files (m0591:33509), so a child transcript can never be listed
    as a resumable conversation. GA's children used to create their session
    beside the user's, which put teammate task traffic into /resume.
    """
    if not isinstance(identity, dict) or not identity.get("parent_session_id"):
        return None
    session_data = str(identity.get("session_data_dir") or "").strip()
    if session_data:
        return Path(session_data) / SUBAGENT_SESSIONS_DIRNAME
    project_data = identity.get("project_data_dir")
    if not project_data and identity.get("project_root"):
        try:
            project_data = str(project_session_root(identity.get("project_root"),
                                                    identity.get("data_root")))
        except Exception:
            project_data = None
    if project_data:
        return (Path(project_data) / str(identity["parent_session_id"])
                / "subagents" / SUBAGENT_SESSIONS_DIRNAME)
    return None


def ensure_agent_session(agent, *, root=None, frontend=None, identity=None):
    resumed_from_v1 = bool(getattr(agent, "_resumed_from_v1", False))
    resumed_from_v1_path = getattr(agent, "session_path", None)
    if root is None and resumed_from_v1_path:
        root = str(Path(resumed_from_v1_path).parent)
    if getattr(agent, "session_path", None) and getattr(agent, "session_id", None):
        if resumed_from_v1 and _detect_session_version(agent.session_path) == 1:
            # A v1 file is read-only. Continuing a restored v1 session creates a
            # new v2 branch file instead of appending v2 events to the legacy
            # transcript. The old file remains available for audit/rollback.
            agent.session_path = None
            agent.session_id = None
            agent.session_turn_id = 0
        else:
            if not hasattr(agent, "session_turn_id"):
                try:
                    agent.session_turn_id = load_session(agent.session_path).rounds
                except Exception:
                    agent.session_turn_id = 0
            return agent.session_path
    sid = new_session_id()
    identity = identity or identity_from_environment()
    project_cwd = (identity or {}).get("project_root") or os.getcwd()
    if root is None:
        child_root = subagent_session_root(identity)
        if child_root is not None:
            root = child_root
        elif identity and identity.get("project_root"):
            root = project_session_root(
                identity.get("project_root"),
                identity.get("data_root"),
            )
        else:
            # Legacy/direct construction remains on the historical root. New
            # CLI/frontend sessions carry explicit identity, so a missing
            # project root never silently creates a project bucket here.
            root = DEFAULT_ROOT
    path = create_session(root=root, cwd=project_cwd, session_id=sid, frontend=frontend, identity=identity)
    agent.session_id = sid
    agent.session_path = path
    agent.session_turn_id = 0
    agent._resumed_from_v1 = False
    if identity:
        agent.project_root = identity.get("project_root")
        agent.launch_cwd = identity.get("launch_cwd")
        agent.original_cwd = identity.get("original_cwd")
        agent.data_root = identity.get("data_root")
        agent.project_key = identity.get("project_key")
        roots = paths.project_roots(
            project=identity.get("project_root"),
            data_root=identity.get("data_root"),
        )
        agent.project_data_dir = str(roots.project_data_dir)
        agent.tool_cwd = str(roots.project_root)
    if resumed_from_v1:
        agent._resumed_from_v1_path = resumed_from_v1_path
        try:
            source_rounds = load_session(resumed_from_v1_path).rounds
        except Exception:
            source_rounds = 0
        append_event(path, {
            "version": 2,
            "type": "resumed_from",
            "session_id": sid,
            "source_path": resumed_from_v1_path,
            "source_rounds": int(source_rounds or 0),
            "created_at": _now_iso(),
        })
    return path


def current_backend_history(agent):
    backend = getattr(getattr(agent, "llmclient", None), "backend", None)
    return copy.deepcopy(getattr(backend, "history", []) or [])


def _backend_history_tail(agent, start):
    backend = getattr(getattr(agent, "llmclient", None), "backend", None)
    history = getattr(backend, "primary", backend)
    history = getattr(history, "history", []) if history is not None else []
    start = max(0, min(int(start or 0), len(history or [])))
    return copy.deepcopy((history or [])[start:])


def _record_agent_turn_v2(agent, path, *, turn_id, user_text, assistant_text,
                          backend_history_before):
    session_id = getattr(agent, "session_id")
    if isinstance(backend_history_before, int):
        delta = _backend_history_tail(agent, backend_history_before)
    else:
        before = list(backend_history_before or [])
        after = current_backend_history(agent)
        delta = _v2_delta_from_history(
            before, after, fallback_text=user_text or assistant_text or ""
        )

    # The backend history after a real turn normally contains the user request
    # and one or more assistant/tool-result messages.  Persist only that delta.
    batch: list[dict] = []
    now_ts = _now_iso()

    def _queue_message(role, blocks, origin=None, parent=None, text=""):
        event_uuid = uuid.uuid4().hex
        ev = {
            "version": 2,
            "type": "message",
            "session_id": session_id,
            "uuid": event_uuid,
            "parent_uuid": parent,
            "turn_id": None if turn_id is None else int(turn_id),
            "role": str(role or "user"),
            "blocks": blocks or [],
            "created_at": now_ts,
        }
        if origin is not None:
            ev["origin"] = origin
        if text:
            ev["text"] = str(text)
        batch.append(ev)
        return event_uuid

    first_uuid = None
    last_uuid = None
    parent_uuid = None
    for message in delta:
        role = str(message.get("role") or "user")
        blocks = message.get("content")
        if isinstance(blocks, str):
            blocks = [{"type": "text", "text": blocks}]
        elif not isinstance(blocks, list):
            blocks = [{"type": "text", "text": str(blocks)}]
        origin = _message_origin(role, blocks)
        event_uuid = _queue_message(
            role,
            blocks,
            origin=origin,
            parent=parent_uuid,
            text=_message_text_from_blocks(blocks),
        )
        first_uuid = first_uuid or event_uuid
        last_uuid = event_uuid
        parent_uuid = event_uuid

    if first_uuid is None:
        text = str(user_text or "")
        if text:
            first_uuid = _queue_message(
                "user",
                [{"type": "text", "text": text}],
                origin={"kind": "human"},
                text=text,
            )
            last_uuid = first_uuid
    if last_uuid is None:
        text = str(assistant_text or "")
        if text:
            last_uuid = _queue_message(
                "assistant",
                [{"type": "text", "text": text}],
                origin={"kind": "assistant"},
                parent=first_uuid,
                text=text,
            )
            first_uuid = first_uuid or last_uuid
    if first_uuid is None:
        return
    batch.append({
        "version": 2,
        "type": "turn_end",
        "session_id": session_id,
        "turn_id": int(turn_id),
        "first_uuid": first_uuid,
        "last_uuid": last_uuid,
        "created_at": now_ts,
    })
    handler = getattr(agent, "handler", None)
    working = getattr(handler, "working", None) if handler is not None else None
    client = getattr(agent, "llmclient", None)
    backend = getattr(client, "backend", None)
    working_event = {
        "version": 2,
        "type": "working_state",
        "session_id": session_id,
        "turn_id": None if turn_id is None else int(turn_id),
        "created_at": now_ts,
        "handler_working": _lightweight_handler_working(working),
        "last_tools": str(getattr(client, "last_tools", "") or "") if client is not None else "",
    }
    last_usage_tokens = getattr(backend, "last_usage_tokens", None) if backend is not None else None
    if isinstance(last_usage_tokens, dict):
        working_event["last_usage_tokens"] = last_usage_tokens
    session_output_tokens = getattr(backend, "session_output_tokens", None) if backend is not None else None
    if session_output_tokens is not None:
        try:
            working_event["session_output_tokens"] = int(session_output_tokens)
        except Exception:
            pass
    batch.append(working_event)
    append_events(path, batch)


def record_agent_turn(agent, *, user_text, assistant_text, source, backend_history_before):
    path = ensure_agent_session(agent)
    turn_id = int(getattr(agent, "session_turn_id", 0) or 0) + 1
    agent.session_turn_id = turn_id
    if _detect_session_version(path) == 2:
        _record_agent_turn_v2(
            agent,
            path,
            turn_id=turn_id,
            user_text=user_text,
            assistant_text=assistant_text,
            backend_history_before=backend_history_before,
        )
        return
    record_turn(
        path,
        session_id=getattr(agent, "session_id"),
        turn_id=turn_id,
        source=source,
        user_text=user_text,
        assistant_text=assistant_text,
        backend_history_before=backend_history_before,
        backend_history_after=current_backend_history(agent),
    )
