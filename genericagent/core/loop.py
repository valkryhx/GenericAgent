import concurrent.futures, hashlib, json, re, os, queue, sys, threading, time
from genericagent.core.errors import ContextOverflowError

from genericagent.core.tool_results.budget import budget_tool_result
from dataclasses import dataclass
from typing import Any, Optional
@dataclass
class StepOutcome:
    data: Any
    next_prompt: Optional[str] = None
    should_exit: bool = False
def try_call_generator(func, *args, **kwargs):
    ret = func(*args, **kwargs)
    if hasattr(ret, '__iter__') and not isinstance(ret, (str, bytes, dict, list)): ret = yield from ret
    return ret

class BaseHandler:
    def tool_before_callback(self, tool_name, args, response): pass
    def tool_after_callback(self, tool_name, args, response, ret): pass
    def turn_end_callback(self, response, tool_calls, tool_results, turn, next_prompt, exit_reason): return next_prompt
    def dispatch(self, tool_name, args, response, index=0, tool_num=1):
        method_name = f"do_{tool_name}"
        if hasattr(self, method_name):
            args['_index'] = index; args['_tool_num'] = tool_num
            prer = yield from try_call_generator(self.tool_before_callback, tool_name, args, response)
            # A tool failure is the model's to read, not the process's to die from. Before
            # this guard a ValueError raised inside a tool (e.g. `send_message` addressed to
            # a name no agent owns) unwound `agent_runner_loop` -> `_drain_agent_stream` ->
            # `Agent.run`, killing the whole worker thread. The model then never saw why,
            # and the supervisor had to resume a worker mid-task. Anything a tool raises is
            # turned into an error result with the tool's own words, so the next turn can
            # correct the arguments. Only descendants of `Exception` are caught:
            # KeyboardInterrupt / SystemExit must still stop the process.
            try:
                ret = yield from try_call_generator(getattr(self, method_name), args, response)
            except Exception as tool_error:
                error_text = f"{type(tool_error).__name__}: {tool_error}"
                yield f"[Tool error] {tool_name}: {error_text}" + chr(10)
                return StepOutcome(
                    {"status": "error", "tool_error": {"tool_name": str(tool_name), "error": error_text}},
                    next_prompt=(
                        f"工具 `{tool_name}` 执行失败：{error_text}。"
                        "请修正参数后重试，或改用其它可行做法；不要原样重试同一调用。"
                    ),
                )
            _ = yield from try_call_generator(self.tool_after_callback, tool_name, args, response, ret)
            return ret
        elif tool_name == 'bad_json': return StepOutcome(None, next_prompt=args.get('msg', 'bad_json'), should_exit=False)
        else:
            yield f"未知工具: {tool_name}\n"
            return StepOutcome(None, next_prompt=f"未知工具 {tool_name}", should_exit=False)

def json_default(o): return list(o) if isinstance(o, set) else str(o)
def exhaust(g):
    try:
        while True: next(g)
    except StopIteration as e: return e.value


def _counted_stream(gen, counter):
    """Pass a chat stream through while counting what reached the display.

    The retry boundary can re-issue the request silently only while nothing has
    been shown; once a chunk is out, the user is told the partial reply is
    discarded (an upstream rejection that arrives mid-stream cannot be retracted).
    """
    while True:
        try:
            chunk = next(gen)
        except StopIteration as stop:
            return stop.value
        counter[0] += 1
        yield chunk

def get_pretty_json(data):
    # Keep the args payload valid JSON and semantically identical. The earlier
    # implementation rewrote string values (`\n` -> real newline and `; ` ->
    # `;\n  `), which both invalidated multi-line `code_run` JSON and could
    # change a script's string literals. Formatting belongs to display code.
    return json.dumps(data, indent=2, ensure_ascii=False)

# Tools with no shared handler state and no process-global side effects can
# overlap. Everything else keeps the original strictly-ordered execution:
# browser control, code_run (it can chdir the process), writes, subagent
# control, and ask_user all depend on ordering or on exclusive access.
#
# file_glob / file_grep are pure reads: they walk the tree, touch no handler
# state, and do not change cwd, so overlapping them is safe.
_PARALLEL_SAFE_TOOLS = frozenset({
    "file_read", "file_glob", "file_grep",
    "list_agents", "read_agent_result", "task_list", "task_get", "team_status",
    "web_fetch",
})
_PATH_SCOPED_WRITE_TOOLS = frozenset({"file_patch", "file_write", "file_multi_patch"})
_TOOL_EXECUTOR: concurrent.futures.ThreadPoolExecutor | None = None
_TOOL_EXECUTOR_LOCK = threading.Lock()


def _get_tool_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _TOOL_EXECUTOR
    if _TOOL_EXECUTOR is None:
        with _TOOL_EXECUTOR_LOCK:
            if _TOOL_EXECUTOR is None:
                _TOOL_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                    max_workers=8, thread_name_prefix="ga-tool"
                )
    return _TOOL_EXECUTOR


def _tool_execution_mode(tool_name):
    """Return "parallel" for tools that are safe to run concurrently."""
    name = str(tool_name or "")
    if name.startswith("mcp__"):
        return "parallel"
    return "parallel" if name in _PARALLEL_SAFE_TOOLS else "sequential"


def _normalized_tool_path(tc) -> str | None:
    args = tc.get("args") if isinstance(tc, dict) else None
    if not isinstance(args, dict):
        return None
    raw = args.get("path")
    if not raw or not isinstance(raw, str):
        return None
    try:
        return os.path.normcase(os.path.normpath(raw.strip()))
    except Exception:
        return raw.strip()


def _batch_tool_calls(tool_calls):
    """Resource-conflict-aware DAG wave builder.

    Pure-read tools and path-scoped file writes (`file_patch`/`file_write`/`file_multi_patch`)
    operating on pairwise-disjoint paths overlap in the same parallel wave, while any
    RAW/WAR/WAW conflict on the same path or any exclusive tool starts a new ordered wave.
    """
    batches = []
    cur_mode = None
    cur_items = []
    cur_reads: set[str] = set()
    cur_writes: set[str] = set()

    def _flush():
        nonlocal cur_mode, cur_items, cur_reads, cur_writes
        if cur_items:
            batches.append((cur_mode, cur_items))
        cur_mode = None
        cur_items = []
        cur_reads = set()
        cur_writes = set()

    for index, tc in enumerate(tool_calls):
        name = str(tc.get("tool_name") or "")
        base_mode = _tool_execution_mode(name)
        tpath = _normalized_tool_path(tc)
        is_scoped_write = name in _PATH_SCOPED_WRITE_TOOLS and bool(tpath)
        if base_mode == "parallel":
            # A read conflicts with a prior write to the same path (RAW)
            if cur_mode == "parallel" and (not tpath or tpath not in cur_writes):
                cur_items.append((index, tc))
                if tpath:
                    cur_reads.add(tpath)
            else:
                _flush()
                cur_mode = "parallel"
                cur_items = [(index, tc)]
                if tpath:
                    cur_reads.add(tpath)
        elif is_scoped_write:
            # A path-scoped write conflicts with any prior read or write to the same path (WAR/WAW)
            if cur_mode == "parallel" and tpath not in cur_reads and tpath not in cur_writes:
                cur_items.append((index, tc))
                cur_writes.add(tpath)
            else:
                _flush()
                cur_mode = "parallel"
                cur_items = [(index, tc)]
                cur_writes.add(tpath)
        else:
            if cur_mode == "sequential":
                cur_items.append((index, tc))
            else:
                _flush()
                cur_mode = "sequential"
                cur_items = [(index, tc)]
    _flush()
    return batches


_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def _parse_tool_call_arguments(raw_arguments) -> dict:
    """Safely parse LLM tool call arguments with lightweight JSON self-repair."""
    if isinstance(raw_arguments, dict):
        return dict(raw_arguments)
    raw = str(raw_arguments or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"_value": parsed}
    except Exception:
        pass
    # Lightweight deterministic repair: strip trailing commas before } or ]
    cleaned = _TRAILING_COMMA_RE.sub(r"\1", raw)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"_raw": raw}


class _DoomLoopGuard:
    """Detect identical failing tool calls and trip a circuit breaker on the 3rd repeat."""

    def __init__(self, trip_threshold: int = 3):
        self.trip_threshold = max(2, int(trip_threshold))
        self._fail_streaks: dict[str, int] = {}

    @staticmethod
    def _signature(tool_name: str, args: dict) -> str:
        clean = {k: v for k, v in (args or {}).items() if not str(k).startswith("_")}
        raw = json.dumps(clean, ensure_ascii=False, sort_keys=True, default=str)
        return f"{tool_name}:{hashlib.sha256(raw.encode('utf-8', errors='replace')).hexdigest()[:16]}"

    @staticmethod
    def _is_error_outcome(outcome) -> bool:
        if outcome is None:
            return False
        data = getattr(outcome, "data", None)
        if isinstance(data, dict):
            if str(data.get("status", "")).lower() == "error":
                return True
            if data.get("tool_error"):
                return True
        if isinstance(data, str) and data.lstrip().startswith(("[Error]", "Error:")):
            return True
        return False

    def should_block(self, tool_name: str, args: dict) -> tuple[bool, int]:
        if tool_name in ("no_tool", "ask_user", "ask_user_question"):
            return False, 0
        sig = self._signature(tool_name, args)
        count = self._fail_streaks.get(sig, 0)
        return count >= (self.trip_threshold - 1), count

    def observe(self, tool_name: str, args: dict, outcome) -> int:
        if tool_name in ("no_tool", "ask_user", "ask_user_question"):
            return 0
        sig = self._signature(tool_name, args)
        if self._is_error_outcome(outcome):
            cnt = self._fail_streaks.get(sig, 0) + 1
            self._fail_streaks[sig] = cnt
            return cnt
        self._fail_streaks.pop(sig, None)
        return 0


def _tool_header(tool_name, args, verbose):
    if tool_name == "no_tool":
        return None
    if verbose:
        return f"⏺ Tool: `{tool_name}` args:\n````text\n{get_pretty_json(args)}\n````\n"
    return f"⏺ {tool_name}({_compact_tool_args(tool_name, args)})\n\n\n"


def _dispatch_tool(handler, response, tool_name, args, index, tool_num):
    """Drive one dispatch generator and return (yielded_texts, outcome)."""
    gen = handler.dispatch(tool_name, args, response, index=index, tool_num=tool_num)
    if not hasattr(gen, "__next__"):
        return [], gen
    texts = []
    try:
        while True:
            chunk = next(gen)
            if chunk:
                texts.append(chunk)
    except StopIteration as e:
        return texts, e.value


def _run_single_tool(handler, response, tool_call, index, tool_num, verbose):
    """Run one tool call, streaming its output exactly as the old loop did.

    Verbose mode streams each chunk to the caller. Non-verbose mode discards
    the intermediate chunks and returns only the outcome, which is what the
    original ``exhaust(proxy())`` path did.
    """
    name = tool_call.get("tool_name")
    args = dict(tool_call.get("args") or {})
    header = _tool_header(name, args, verbose)
    if header:
        yield header
    gen = handler.dispatch(name, args, response, index=index, tool_num=tool_num)
    if not hasattr(gen, "__next__"):
        return gen
    if not verbose:
        return exhaust(gen)
    try:
        first = next(gen)
    except StopIteration as e:
        return e.value
    # The fence opens only once the generator has produced something, exactly
    # as in the original loop.
    yield "`````\n"
    yield first
    last_chunk = first
    outcome = None
    while True:
        try:
            chunk = next(gen)
        except StopIteration as e:
            outcome = e.value
            break
        if chunk:
            last_chunk = chunk
        yield chunk
    # A tool may yield text without a trailing newline (for example the
    # workflow launch result). Without this break the closing fence is
    # concatenated onto the content line, and a later stream-commit segment
    # can start with an unmatched opening fence, swallowing later Turn headers.
    if last_chunk and not str(last_chunk).endswith("\n"):
        yield "\n"
    yield "`````\n"
    return outcome

def _run_parallel_tools(handler, response, batch, tool_num, verbose):
    """Run a batch of independent tool calls concurrently.

    Yields streamed tool output as it arrives. Returns one
    ``(index, tool_call, outcome)`` tuple per tool, in the original order, so
    the caller can use ``yield from`` and still get the results. Threads only
    ever run calls whose mode is "parallel", so no handler state is touched
    from two threads at once.
    """
    sink = queue.Queue()
    close = "`````\n"
    # Fences must be emitted in pairs around *content*, exactly like
    # `_run_single_tool`: open before the first chunk, close after the last.
    #
    # This used to yield a bare `close` after every header instead, which is not
    # a pair — it is an unmatched closer sitting between two headers. After the
    # UI folds the headers it becomes `● chip1 / ``` / ● chip2 / ``` `, and that
    # surviving opener renders the *second* chip as a cyan code block until the
    # matching closer arrives (the reported green-then-black flash in a parallel
    # MCP batch). Nothing in the UI can fully repair it: mid-stream the closer has
    # not arrived yet, so the fence is genuinely open and Markdown is right to
    # paint it. Fix the shape at the source.
    for index, tool_call in batch:
        header = _tool_header(tool_call.get("tool_name"), tool_call.get("args", {}), verbose)
        if header:
            yield header

    def worker(index, tool_call):
        name = tool_call.get("tool_name")
        args = dict(tool_call.get("args") or {})
        try:
            texts, outcome = _dispatch_tool(handler, response, name, args, index, tool_num)
            for chunk in texts:
                sink.put(("text", index, chunk))
            if texts and texts[-1] and not str(texts[-1]).endswith("\n"):
                sink.put(("text", index, "\n"))
            sink.put(("outcome", index, outcome))
        except BaseException as e:  # re-raised on the agent thread below
            sink.put(("error", index, e))

    executor = _get_tool_executor()
    futures = [executor.submit(worker, index, tool_call) for index, tool_call in batch]

    pending = {index for index, _ in batch}
    outcomes = {}; failures = {}
    # Per-tool fence state: open before a tool's first chunk, close after its
    # last. `_run_single_tool` does the same thing, so a parallel batch now emits
    # the same shape a serial call does, once per tool.
    open_fence: dict[int, bool] = {}
    while pending:
        kind, index, payload = sink.get()
        if kind == "text":
            if verbose:
                if not open_fence.get(index):
                    open_fence[index] = True
                    yield close
                yield payload
        elif kind == "outcome":
            outcomes[index] = payload
            if verbose:
                if open_fence.get(index):
                    # Close only a fence this tool actually opened: a tool whose
                    # output never arrived must not leave a bare closer behind.
                    yield close
                open_fence[index] = False
            pending.discard(index)
        else:
            failures[index] = payload
            pending.discard(index)
    for fut in futures:
        try:
            fut.result(timeout=1.0)
        except Exception:
            pass
    for index in sorted(failures):
        raise failures[index]
    # Returned (not yielded) so callers can use ``yield from`` and still receive
    # the outcome tuples; the strings above stream straight through.
    return [(index, tool_call, outcomes.get(index)) for index, tool_call in batch]

def _notification_bus_kwargs(handler):
    """The bus coordinates the main agent's own subagents were written to.

    A bare project root is not enough: the writer uses the project bucket
    (``<projectData>/<session>/subagents``) while ``<projectRoot>/temp/subagents`` is the
    legacy layout. Passing the agent's real identity makes the reader resolve the same
    directory the manager writes to.
    """
    parent = getattr(handler, "parent", None)
    if parent is None:
        return {}
    kwargs = {}
    data_root = getattr(parent, "data_root", None)
    if data_root:
        kwargs["data_root"] = str(data_root)
    session_id = str(getattr(parent, "session_id", "") or "").strip()
    if session_id:
        kwargs["session_id"] = session_id
    return kwargs


def _main_agent_project_root(handler):
    """Project root used for the notification stream, or ``None`` for a child.

    Only the interactive main agent consumes subagent notifications. A subagent
    or workflow child must not drain its siblings' results: it has its own
    ``task_dir``, and a workflow child's parent is a synthetic namespace that
    carries one too. Either marker means "not the owner of this stream".
    """
    parent = getattr(handler, "parent", None)
    if parent is None:
        return None
    if getattr(parent, "task_dir", None):
        return None
    if getattr(parent, "is_subagent", False):
        return None
    root = getattr(parent, "project_root", None)
    # No fallback to paths.PROJECT_ROOT on purpose: the interactive main agent always
    # carries project_root (core/app.py sets it during init), while a test stub or a
    # handler built without one should not silently read the real repository's stream.
    # A host that omits it keeps the old turn-start-only delivery instead.
    return str(root) if root else None


def _peek_pending_notifications(handler):
    """Render pending subagent notifications without consuming them."""
    root = _main_agent_project_root(handler)
    if not root:
        return "", None
    try:
        from genericagent.agents.notifications import peek_subagent_notifications_prompt

        return peek_subagent_notifications_prompt(root, **_notification_bus_kwargs(handler))
    except Exception:
        # A notification is never a reason to abort the turn; it will be
        # retried at the next fold point because nothing was acked.
        return "", None


def _ack_pending_notifications(handler, ack_upto):
    """Advance the cursor once the injected text reached the model."""
    root = _main_agent_project_root(handler)
    if not root or not ack_upto:
        return
    try:
        from genericagent.agents.notifications import ack_subagent_notifications

        ack_subagent_notifications(root, ack_upto, **_notification_bus_kwargs(handler))
    except Exception:
        pass


def _consume_queued_prompts(handler):
    """Drain prompts the user typed while this turn was running.

    Folded in at the same point as subagent notifications: after the tool batch, before
    the next ``chat()``. That is the only moment a mid-turn message can reach the model
    without aborting the turn, and it is also the point a long synchronous tool call
    (``wait_agent``) eventually reaches, so the wait stops being a black hole.

    Returns ``""`` for the many callers that have no queue: subagents, workflow children
    and the unit-test stubs. Delivery is destructive on purpose -- a message that was
    handed to the model must not be handed over again on the next boundary.
    """
    getter = getattr(handler, "pending_prompts", None)
    if getter is None:
        return ""
    try:
        queue = getter()
    except Exception:
        return ""
    if queue is None:
        return ""
    try:
        drained = queue.drain()
    except Exception:
        return ""
    if not drained:
        return ""
    from genericagent.core.pending_input import render_queued_prompts

    return render_queued_prompts(drained)


def _history_list(client):
    """The session history this client appends to (None for text-only fakes)."""
    backend = getattr(client, "backend", None)
    history = getattr(backend, "history", None)
    return history if isinstance(history, list) else None


def _rollback_overflow(client, history_len, last_tools, pending_ids):
    """Undo everything a failed attempt wrote, so a retry starts clean.

    ``BaseSession.ask`` appends the user message before the request is made; an
    overflow rejection must not leave that message (or a half-set tool-id state)
    behind, or the retry would send it twice.
    """
    history = _history_list(client)
    if history is not None and len(history) > history_len:
        del history[history_len:]
    if hasattr(client, "last_tools"):
        client.last_tools = last_tools
    if hasattr(client, "_pending_tool_ids"):
        client._pending_tool_ids = list(pending_ids)
    backend = getattr(client, "backend", None)
    if hasattr(backend, "last_provider_error"):
        backend.last_provider_error = ""


def _compact_after_overflow(handler):
    """Summarize the conversation so the retried request fits."""
    agent = getattr(handler, "parent", None)
    if agent is None:
        return False
    try:
        from genericagent.core.context import compact_agent_context
        result = compact_agent_context(
            agent,
            instructions=("Context overflow recovery inside a turn: keep the user task, "
                          "decisions, files and the latest tool results."),
        )
    except Exception:
        return False
    return bool(getattr(result, "ok", False))


def _proactive_in_turn_microcompact(client) -> int:
    """回合内主动微压缩：在长任务撞上硬裁剪前，无损清理旧大 tool_result 正文以释放上下文。"""
    backend = getattr(client, "backend", None)
    history = getattr(backend, "history", None)
    if not isinstance(history, list) or len(history) <= 12:
        return 0
    soft_limit = int(getattr(backend, "auto_compact_tokens", 0) or 0)
    if soft_limit <= 0:
        return 0
    try:
        from genericagent.core import tokens as token_meter
        from genericagent.llm.core import compress_history_tags

        est = token_meter.estimate_context_tokens(history, getattr(backend, "last_usage_tokens", None))
        if est >= int(soft_limit * 0.85):
            before = len(history)
            compress_history_tags(history, keep_recent=10)
            return before
    except Exception:
        return 0
    return 0


def agent_runner_loop(client, system_prompt, user_input, handler, tools_schema, max_turns=40, verbose=True, initial_user_content=None):
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": initial_user_content if initial_user_content is not None else user_input}
    ]
    turn = 0;  handler.max_turns = max_turns
    # Set when a fold point injects notifications into the message that the
    # *next* chat() will read. The cursor only advances after that chat()
    # returns, so a failure there replays the same notices instead of losing
    # them.
    pending_notification_ack = None
    trace_latency = os.environ.get("GA_LATENCY_TRACE") == "1"
    doom_guard = _DoomLoopGuard(trip_threshold=3)
    while turn < handler.max_turns:
        turn += 1; turnstr = f'LLM Running (Step {turn}) ...'
        if handler.parent.task_dir: turnstr = f'Step {turn} ...'
        if verbose: turnstr = f'**{turnstr}**'
        yield f"\n\n{turnstr}\n\n"
        # 不再每 10 轮强行清空 client.last_tools，保护 Prompt Cache 前缀稳定命中
        if turn >= 4:
            _proactive_in_turn_microcompact(client)
        response = None
        history_len = len(_history_list(client) or [])
        saved_last_tools = getattr(client, "last_tools", "")
        saved_pending_ids = list(getattr(client, "_pending_tool_ids", []) or [])
        # Retryable request boundary: an upstream prompt-too-long rejection unwinds
        # to this point, compacts, and re-issues only the model call -- the user
        # message, executed tools and hooks are untouched.
        for attempt in (1, 2):
            shown = [0]
            try:
                response_gen = _counted_stream(
                    client.chat(messages=messages, tools=tools_schema), shown)
                if verbose:
                    response = yield from response_gen
                    yield chr(10) * 2
                else:
                    response = exhaust(response_gen)
                    cleaned = _clean_content(response.content)
                    if cleaned: yield cleaned + chr(10)
                break
            except ContextOverflowError:
                _rollback_overflow(client, history_len, saved_last_tools, saved_pending_ids)
                if attempt == 2 or not _compact_after_overflow(handler):
                    raise
                yield (chr(10) * 2 + '[context overflow] upstream rejected the request as too long: '
                       'compacted the conversation and retrying this step.'
                       + (' The partial reply above is discarded.' if shown[0] else '')
                       + chr(10) * 2)
        # The messages handed to this chat() -- including any notification text a
        # previous fold point prepended -- have now been read by the model, so the
        # cursor can move. Acking before the call would drop the notices whenever
        # the call fails.
        if pending_notification_ack:
            _ack_pending_notifications(handler, pending_notification_ack)
            pending_notification_ack = None
        # Keep the committed model message separate from the display stream.
        # CC 303's Stop payload uses the last assistant transcript message's
        # text (m0459 Spe -> g_(messages) -> Io(content).trim()), not rendered
        # turn banners or tool progress. App consumes this for transcript and
        # hook payloads while the existing full_resp stream remains unchanged.
        if response is not None:
            handler.last_assistant_message = _clean_content(response.content)


        prepare_start = time.perf_counter() if trace_latency else 0.0
        if not response.tool_calls:
            tool_calls = [{'tool_name': 'no_tool', 'args': {}}]
        else:
            tool_calls = [
                {'tool_name': tc.function.name, 'args': _parse_tool_call_arguments(tc.function.arguments), 'id': tc.id}
                for tc in response.tool_calls
            ]

        tool_results = []; next_prompts = set(); exit_reason = {}
        handler.current_turn = turn
        tool_num = len(tool_calls)
        # 前置中间件：统一拦截损坏/截断的 `_raw` 参数以及 Doom-Loop 熔断，避免无效工具执行与参数静默穿透
        executable_calls = []
        intercepted_outcomes: dict[int, tuple[dict, StepOutcome]] = {}
        for idx, tc in enumerate(tool_calls):
            tname = str(tc.get("tool_name") or "")
            targs = tc.get("args") or {}
            if isinstance(targs, dict) and "_raw" in targs and tname != "spawn_agent":
                raw_preview = str(targs.get("_raw") or "")[:240]
                err_msg = (
                    f"工具 `{tname}` 参数 JSON 格式损坏或被输出长度截断（_raw 预览: {raw_preview!r}）。"
                    "请缩小单次参数体积、拆分成更小的编辑步骤并确保输出合法 JSON 后重试。"
                )
                yield f"[Tool repair] {tname}: 参数 JSON 损坏/截断，已拦截\n"
                intercepted_outcomes[idx] = (
                    tc,
                    StepOutcome({"status": "error", "msg": err_msg}, next_prompt=err_msg),
                )
                continue
            blocked, fail_cnt = doom_guard.should_block(tname, targs)
            if blocked:
                trip_msg = (
                    f"[Doom-Loop 熔断] 工具 `{tname}` 携带完全相同的参数已连续失败 {fail_cnt} 次，"
                    "本次重复调用已被拦截。请停止原样重试：先用 file_read / file_grep / code_run 排查真实根因，再改用新方案。"
                )
                yield f"{trip_msg}\n"
                intercepted_outcomes[idx] = (
                    tc,
                    StepOutcome({"status": "error", "msg": trip_msg, "doom_loop_blocked": True}, next_prompt=trip_msg),
                )
                continue
            executable_calls.append((idx, tc))

        batches = _batch_tool_calls([tc for _, tc in executable_calls])
        orig_index_map = [idx for idx, _ in executable_calls]
        prepare_ms = (time.perf_counter() - prepare_start) * 1000 if trace_latency else 0.0
        executed_map: dict[int, tuple[dict, Any]] = dict(intercepted_outcomes)
        for mode, batch in batches:
            batch_outcomes = []
            execution_start = time.perf_counter() if trace_latency else 0.0
            remapped_batch = [(orig_index_map[local_i], tc) for local_i, tc in batch]
            if mode == 'parallel' and len(remapped_batch) > 1:
                for ii, tc, outcome in (yield from _run_parallel_tools(handler, response, remapped_batch, tool_num, verbose)):
                    batch_outcomes.append((ii, tc, outcome))
            else:
                for ii, tc in remapped_batch:
                    outcome = yield from _run_single_tool(handler, response, tc, ii, tool_num, verbose)
                    batch_outcomes.append((ii, tc, outcome))
            packing_start = time.perf_counter() if trace_latency else 0.0
            for ii, tc, outcome in batch_outcomes:
                tname = str(tc.get("tool_name") or "")
                streak = doom_guard.observe(tname, tc.get("args") or {}, outcome)
                if streak == doom_guard.trip_threshold - 1 and outcome is not None and outcome.next_prompt:
                    outcome = StepOutcome(
                        outcome.data,
                        next_prompt=f"{outcome.next_prompt}\n[提示] `{tname}` 相同参数已连续失败 {streak} 次，请先诊断根因并修改参数，再原样重试将触发熔断。",
                        should_exit=outcome.should_exit,
                    )
                executed_map[ii] = (tc, outcome)
            if trace_latency and response.tool_calls:
                metrics = {
                    "stage": "tool_batch", "turn": turn, "calls": len(batch), "mode": mode,
                    "prepare_ms": round(prepare_ms, 3),
                    "execution_ms": round((packing_start - execution_start) * 1000, 3),
                    "pack_ms": round((time.perf_counter() - packing_start) * 1000, 3),
                }
                try:
                    print("[ga-latency] " + json.dumps(metrics), file=sys.stderr)
                except (OSError, ValueError):
                    pass
        for ii in sorted(executed_map):
            tc, outcome = executed_map[ii]
            tool_name, tid = tc.get('tool_name'), tc.get('id', '')
            if outcome is None:
                continue
            if outcome.should_exit:
                exit_reason = {'result': 'EXITED', 'data': outcome.data}; break
            if not outcome.next_prompt:
                exit_reason = {'result': 'CURRENT_TASK_DONE', 'data': outcome.data}; break
            if outcome.next_prompt.startswith('未知工具'): client.last_tools = ''
            if outcome.data is not None and tool_name != 'no_tool':
                structured = type(outcome.data) in [dict, list]
                datastr = json.dumps(outcome.data, ensure_ascii=False, default=json_default) if structured else str(outcome.data)
                persist_key = str(tid or f"{tool_name}_{turn}_{ii}")
                try:
                    datastr = budget_tool_result(
                        handler,
                        tool_name,
                        persist_key,
                        datastr,
                        structured=structured,
                    )
                except Exception:
                    # Budgeting is an optimization, never a reason to abort a turn.
                    pass
                tool_results.append({'tool_use_id': tid, 'content': datastr})
            next_prompts.add(outcome.next_prompt)
        if len(next_prompts) == 0 or exit_reason:
            # An explicit exit (EXITED) is a hard stop: never gate it. The
            # app-level turn-end Stop still fires as a fallback (e.g. beep).
            if exit_reason.get('result', '') == 'EXITED':
                break
            # A queued continuation means the turn is NOT actually ending, so
            # the Stop gate must not fire yet (fire it only on a real stop).
            if handler._done_hooks:
                next_prompts.add(handler._done_hooks.pop(0))
            else:
                stop_gate = handler.run_stop_gate(exit_reason) if hasattr(handler, 'run_stop_gate') else ('none', '', None)
                if stop_gate[0] == 'continue':
                    # A Stop hook blocked the turn end: inject its reason and
                    # keep looping instead of breaking (CC blocking semantics).
                    next_prompts.add(stop_gate[1])
                    exit_reason = {}
                elif stop_gate[0] == 'stop':
                    if stop_gate[1]:
                        yield "\n[Stop] " + str(stop_gate[1]) + "\n"
                    break
                else:
                    break
        next_prompt = handler.turn_end_callback(response, tool_calls, tool_results, turn, '\n'.join(next_prompts), exit_reason)
        post_batch = _run_post_tool_batch_hook(handler, tool_calls, tool_results, turn, exit_reason)
        if post_batch.context_text:
            next_prompt += (chr(10) * 2 + '<hook_context>' + chr(10)
                            + post_batch.context_text + chr(10) + '</hook_context>')
        # Fold point: this turn's tools have all finished and the next chat() is
        # about to run, so this is where a background subagent's completion
        # should become visible. Consuming it only at user-turn start (the old
        # behaviour) meant a child that finished mid-task stayed invisible until
        # the user typed again. Prepended, not appended: CC delivers the queued
        # notice ahead of the turn's continuation instruction.
        notif_text, notif_ack = _peek_pending_notifications(handler)
        if notif_text:
            next_prompt = notif_text + chr(10) + next_prompt
            pending_notification_ack = notif_ack
        # Mid-turn user input goes AFTER the notifications and immediately before the
        # continuation instruction: the user is talking to the agent right now, so their
        # message must be the last thing read before the model decides what to do next.
        queued_text = _consume_queued_prompts(handler)
        if queued_text:
            next_prompt = next_prompt + chr(10) + queued_text
        messages = [{"role": "user", "content": next_prompt, "tool_results": tool_results}]   # just new message, history is kept in *Session
    if exit_reason: handler.turn_end_callback(response, tool_calls, tool_results, turn, '', exit_reason)
    return exit_reason or {'result': 'MAX_TURNS_EXCEEDED'}

def _clean_content(text):
    if not text: return ''
    def _shrink_code(m):
        lines = m.group(0).split('\n')
        lang = lines[0].replace('```','').strip()
        body = [l for l in lines[1:-1] if l.strip()]
        if len(body) <= 6: return m.group(0)
        # Never shrink a machine-readable block: a JSON answer is validated by the
        # host, so a "N lines" preview silently destroys a valid result.
        if lang.lower() in ('json', 'json5'):
            return m.group(0)
        body_text = '\n'.join(body).lstrip()
        if body_text[:1] in ('{', '[', '"'):
            try:
                json.loads(body_text)
            except Exception:
                pass
            else:
                return m.group(0)
        preview = '\n'.join(body[:5])
        return f'```{lang}\n{preview}\n  ... ({len(body)} lines)\n```'
    text = re.sub(r'```[\s\S]*?```', _shrink_code, text)
    for p in [r'<file_content>[\s\S]*?</file_content>', r'<tool_(?:use|call)>[\s\S]*?</tool_(?:use|call)>', r'(\r?\n){3,}']:
        text = re.sub(p, '\n\n' if '\\n' in p else '', text)
    return text.strip()

def _compact_tool_args(name, args):
    a = {k: v for k, v in args.items() if k != '_index'}
    for k in ('path',): 
        if k in a: a[k] = os.path.basename(a[k])
    if name == 'update_working_checkpoint': s = a.get('key_info', ''); return (s[:60]+'...') if len(s)>60 else s
    if name == 'ask_user':
        q = str(a.get('question', ''))
        cs = a.get('candidates') or []
        if cs: q += '\ncandidates:\n' + '\n'.join(f'- {c}' for c in cs)
        return q
    s = json.dumps(a, ensure_ascii=False); return (s[:120]+'...') if len(s)>120 else s


def _run_post_tool_batch_hook(handler, tool_calls, tool_results, turn, exit_reason):
    """Emit one PostToolBatch after a complete tool batch, never per call."""
    runtime = getattr(handler, 'hook_runtime', None)
    agent = getattr(handler, 'hook_parent_agent', None) or getattr(handler, 'parent', None)
    if runtime is None and agent is not None:
        runtime = getattr(agent, 'hook_runtime', None)
    if runtime is None or agent is None:
        from genericagent.hooks.models import HookAggregate
        return HookAggregate(event='PostToolBatch')
    tools = [str(tc.get('tool_name') or '') for tc in (tool_calls or []) if tc.get('tool_name') != 'no_tool']
    if not tools:
        from genericagent.hooks.models import HookAggregate
        return HookAggregate(event='PostToolBatch')
    return runtime.run_event(agent, 'PostToolBatch', {
        'turn': int(turn or 0),
        'tool_names': tools,
        'tool_call_count': len(tools),
        'tool_results': list(tool_results or []),
        'exit_reason': dict(exit_reason or {}),
    })
