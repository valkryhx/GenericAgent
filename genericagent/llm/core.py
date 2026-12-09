import copy, os, json, re, time, sys, threading, queue, base64, importlib, uuid
from datetime import datetime
from genericagent import paths
from genericagent.core import tokens as token_meter
from genericagent.core.cache_stats import format_trace, record_usage as record_cache_usage
from genericagent.core.errors import ContextOverflowError, is_context_overflow_error


def _ensure_requests():
    req = globals().get("requests")
    if req is None:
        import requests as _req
        import urllib3 as _urllib3
        _urllib3.disable_warnings(_urllib3.exceptions.InsecureRequestWarning)
        globals()["requests"] = _req
        globals()["urllib3"] = _urllib3
        return _req
    return req
_RESP_CACHE_KEY = str(uuid.uuid4())
DEFAULT_CONTEXT_WIN = 400_000
# 硬裁剪触发后，回收到的目标 token 水位（相对硬线的比例）。保留旧的「压到 6 成」
# 手感，但以 token 计而非字符。
_HARD_TRIM_RECOVER_RATIO = 0.6

def expand_llm_profile_configs(mykeys):
    expanded = dict(mykeys or {})
    profiles = expanded.get('llm_profile_configs')
    if not isinstance(profiles, list):
        return expanded
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        key = str(profile.get('key') or '').strip()
        if not key or 'config' not in key or key in expanded:
            continue
        cfg = dict(profile)
        cfg.pop('key', None)
        expanded[key] = cfg
    return expanded

def _load_mykeys():
    global _mykey_path
    try:
        import mykey; importlib.reload(mykey); _mykey_path = mykey.__file__
        return expand_llm_profile_configs({k: v for k, v in vars(mykey).items() if not k.startswith('_')})
    except ImportError: pass
    _mykey_path = p = str(paths.PROJECT_ROOT / 'mykey.json')
    if not os.path.exists(p): raise Exception('[ERROR] mykey.py or mykey.json not found, please create one from genericagent/llm/templates/mykey_template.py.')
    with open(p, encoding='utf-8') as f: return expand_llm_profile_configs(json.load(f))

_mykey_path = _mykey_mtime = None
def reload_mykeys():
    global _mykey_mtime
    mt = os.stat(_mykey_path).st_mtime_ns if _mykey_path else -1
    if mt == _mykey_mtime: return globals().get('mykeys', {}), False
    mk = _load_mykeys(); _mykey_mtime = os.stat(_mykey_path).st_mtime_ns
    print(f'[Info] Load mykeys from {_mykey_path}')
    globals().update(mykeys=mk)
    if mk.get('langfuse_config'):
        try: from plugins import langfuse_tracing
        except Exception: pass
    return mk, True

def __getattr__(name):  # once guard in PEP 562
    if name == 'mykeys': return reload_mykeys()[0]
    if name == 'requests': return _ensure_requests()
    if name == 'urllib3':
        _ensure_requests()
        return globals()['urllib3']
    raise AttributeError(f"module 'llmcore' has no attribute {name}")

MICROCOMPACT_CLEAR_MARKER = "[old tool result cleared]"
MICROCOMPACT_MIN_SAVINGS_TOKENS = 20000


def _tool_result_text(block):
    """Flatten a tool_result block's content to text (str or text blocks)."""
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for sub in content:
            if isinstance(sub, dict) and sub.get("type") == "text":
                parts.append(str(sub.get("text") or ""))
        return "".join(parts)
    return ""


def compress_history_tags(messages, keep_recent=10, max_len=800, force=False,
                          min_savings_tokens=MICROCOMPACT_MIN_SAVINGS_TOKENS):
    """Clear old tool results instead of blindly truncating every block.

    Claude Code's microcompact empties old ``tool_result`` bodies (keeping the
    newest ones) and only when it can free at least 20K tokens; it never touches
    ``tool_use`` arguments or thinking. GA used to truncate all three to 800
    chars on every fifth request -- which made the model retry with half a
    command -- and had no "is this worth it" gate at all.
    """
    if not isinstance(messages, list) or not messages:
        return messages
    limit = max(0, len(messages) - max(0, int(keep_recent)))
    candidates = []
    for index, message in enumerate(messages):
        if index >= limit:
            break
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            text = _tool_result_text(block)
            if not text or MICROCOMPACT_CLEAR_MARKER in text:
                continue
            candidates.append((block, text))
    if not candidates:
        return messages
    estimated_savings = int(sum(len(text) for _, text in candidates) / token_meter.CHARS_PER_TOKEN_FALLBACK)
    if not force and estimated_savings < int(min_savings_tokens):
        return messages
    for block, _text in candidates:
        block["content"] = MICROCOMPACT_CLEAR_MARKER
    print(f"[Microcompact] cleared {len(candidates)} old tool results, ~{estimated_savings} tokens freed.")
    return messages


def _sanitize_leading_user_msg(msg):
    """把 user 消息里的 tool_result 块改写成纯文本，避免孤立引用。
    history 统一使用 Claude content-block 格式：content 是 list of blocks。"""
    msg = dict(msg)  # 浅拷贝外层 dict
    content = msg.get('content')
    if not isinstance(content, list): return msg
    texts = []
    for block in content:
        if not isinstance(block, dict): continue
        if block.get('type') == 'tool_result':
            c = block.get('content', '')
            if isinstance(c, list):  # content 本身也可能是 list[{type:text,text:...}]
                texts.extend(b.get('text', '') for b in c if isinstance(b, dict))
            else: texts.append(str(c))
        elif block.get('type') == 'text': texts.append(block.get('text', ''))
    msg['content'] = [{"type": "text", "text": '\n'.join(t for t in texts if t)}]
    return msg

_oldprint = print
def safeprint(*argv):
    # ValueError: closed file can surface when a caller briefly redirects sys.stdout
    # to a handle that another thread closes (bridge backend log race). Swallow both.
    try: _oldprint(*argv)
    except (OSError, ValueError): pass
print = safeprint

def trim_messages_history(history, hard_limit_tokens, last_usage=None, owner=None):
    """硬裁剪兜底：估算当前上下文 token 超硬线时，丢最旧消息压回目标水位。

    token 化后（对齐 Codex/CC）：
      - 触发判断用 token_meter.estimate_context_tokens（真实 usage 基准 + 增量估算），
        而非旧的 len(json.dumps)×3 字符估算。
      - 裁剪收敛时已 mutate、真实基准失效，用本会话校准出的 chars/token 比率把每条
        消息折成 token（calibrated_cpt），pop 到低于目标 token 水位。

    hard_limit_tokens：硬线 token 阈值（BaseSession 从 context_win 派生或由配置给定）。
    last_usage：上次成功请求的真实 usage dict（backend.last_usage_tokens），可为 None。
    """
    compress_history_tags(history)
    tokens = token_meter.estimate_context_tokens(history, last_usage)
    print(f'[Debug] Current context: ~{tokens} tokens, {len(history)} messages.')
    if tokens > hard_limit_tokens:
        compress_history_tags(history, keep_recent=4, force=True)   # trim breaks cache, so compress more btw
        # 裁剪过程中无新 API 调用，用校准比率把消息折成 token 来收敛。
        cpt = token_meter.calibrated_cpt(history, last_usage)
        target = hard_limit_tokens * _HARD_TRIM_RECOVER_RATIO
        # Stop at the soft line instead of 60% of the hard line: the soft line is
        # already below the hard line, so the request fits, and the compaction that
        # follows turns what was dropped into a summary. Trimming further only
        # throws away twice the context for no benefit.
        soft = int(getattr(owner, "auto_compact_tokens", 0) or 0) if owner is not None else 0
        if target < soft < hard_limit_tokens:
            target = soft
        # O(N) 预计算每条消息 token 后按前缀切片，彻底消除 while: pop(0); sum(...) 的 O(N^2) 开销。
        msg_costs = [token_meter.estimate_msg_tokens(m, cpt) for m in history]
        cost = sum(msg_costs)
        start = 0
        n = len(history)
        while n - start > 5 and cost > target:
            cost -= msg_costs[start]
            start += 1
            while start < n and history[start].get('role') != 'user':
                cost -= msg_costs[start]
                start += 1
            if start < n and history[start].get('role') == 'user':
                sanitized = _sanitize_leading_user_msg(history[start])
                new_cost = token_meter.estimate_msg_tokens(sanitized, cpt)
                cost += new_cost - msg_costs[start]
                history[start] = sanitized
                msg_costs[start] = new_cost
        if start > 0:
            del history[:start]
        print(f'[Debug] Trimmed context, current: ~{cost} tokens, {len(history)} messages.')
        if owner is not None:
            # The trim is a per-request projection (history is a deepcopy); record
            # it so the turn can compact afterwards and keep the dropped free.
            try:
                owner.last_trim = {
                    "pre_tokens": int(tokens),
                    "post_tokens": int(cost),
                    "dropped": int(len(history)),
                }
            except Exception:
                pass

def auto_make_url(base, path):
    b, p = base.rstrip('/'), path.strip('/')
    if b.endswith('$'): return b[:-1].rstrip('/')
    if b.endswith(p): return b
    return f"{b}/{p}" if re.search(r'/v\d+(/|$)', b) else f"{b}/v1/{p}"

def _note_provider_error(sess, message):
    """Remember the provider's last error so the turn can react (context overflow)."""
    if sess is None or not message:
        return
    try:
        sess.last_provider_error = str(message)
    except Exception:
        pass


def _provider_error_message(evt):
    """Return a human-readable message when a stream/JSON payload is an error object.

    Most OpenAI-compatible proxies return a *bare* error object with no top-level
    "type" (e.g. superapi.buzz deepseek-flash:
    {"error":{"message":"Upstream access forbidden, ...","type":"upstream_error"}}).
    Older code only matched type=="error", so such payloads were silently dropped
    and surfaced downstream as a blank ("empty") response. Return the message so
    callers can raise it instead.
    The response object of the OpenAI Responses API carries an ``error`` field on
    *every* response, set to ``null`` when nothing went wrong. Treating the mere
    presence of the key as an error made every non-error /responses payload look
    like "provider returned an unspecified error" — which also swallowed real
    truncation (status=incomplete) behind a bogus !!!Error sentinel.
    """
    if not isinstance(evt, dict) or "error" not in evt:
        return None
    err = evt.get("error")
    # Responses API 的响应对象永远带 error 字段，无错时为 null。只有 null 才算「没出错」；
    # 空 dict/str 仍按「有 error 字段但没给信息」处理，保留原来的防御性提示。
    if err is None:
        return None
    if isinstance(err, dict):
        msg = err.get("message") or err.get("type") or ""
    else:
        msg = str(err or "")
    return msg or "provider returned an unspecified error"


def _sse_payload(line):
    """Return the JSON payload carried by an SSE line, or None if there is none.

    Handles the standard "data: {...}" form and, additionally, the *bare* JSON line
    some proxies emit for errors with no "data:" prefix (superapi.buzz does this:
    `{"error":{"message":"Upstream access forbidden",...}}`). Without this, such an
    error line is skipped as a non-event line and the whole turn looks like a blank
    (empty) model response.
    """
    if line.startswith("data:"):
        return line[5:].lstrip()
    stripped = line.strip()
    if stripped.startswith("{") and '"error"' in stripped:
        return stripped
    return None


def _parse_claude_json(data, sess=None):
    content_blocks = data.get("content", [])
    _record_usage(data.get("usage", {}), "messages", sess)
    for b in content_blocks:
        if b.get("type") == "text": yield b.get("text", "")
        elif b.get("type") == "thinking": yield ""
    return content_blocks

def _parse_claude_sse(resp_lines, sess=None):
    """Parse Anthropic SSE stream. Yields text chunks, returns list[content_block]."""
    content_blocks = []; current_block = None; tool_json_buf = ""
    stop_reason = None; got_message_stop = False; warn = None
    for line in resp_lines:
        if not line: continue
        line = line.decode('utf-8') if isinstance(line, bytes) else line
        data_str = _sse_payload(line)
        if data_str is None: continue
        if data_str == "[DONE]": break
        try: evt = json.loads(data_str)
        except Exception as e:
            print(f"[SSE] JSON parse error: {e}, line: {data_str[:200]}")
            continue
        evt_type = evt.get("type", "")
        if not evt_type:
            _perr = _provider_error_message(evt)
            if _perr:
                _note_provider_error(sess, _perr)
                if is_context_overflow_error(_perr):
                    raise ContextOverflowError(_perr)
                warn = f"\n\n!!!Error: SSE {_perr}"; break
        if evt_type == "message_start":
            usage = evt.get("message", {}).get("usage", {})
            _record_usage(usage, "messages", sess)
        elif evt_type == "content_block_start":
            block = evt.get("content_block", {})
            if block.get("type") == "text": current_block = {"type": "text", "text": ""}
            elif block.get("type") == "thinking": current_block = {"type": "thinking", "thinking": "", "signature": ""}
            elif block.get("type") == "tool_use":
                current_block = {"type": "tool_use", "id": block.get("id", ""), "name": block.get("name", ""), "input": {}}
                tool_json_buf = ""
        elif evt_type == "content_block_delta":
            delta = evt.get("delta", {})
            if delta.get("type") == "text_delta":
                text = delta.get("text", "")
                if current_block and current_block.get("type") == "text": current_block["text"] += text
                if text: yield text
            elif delta.get("type") == "thinking_delta":
                if current_block and current_block.get("type") == "thinking": current_block["thinking"] += delta.get("thinking", "")
            elif delta.get("type") == "signature_delta":
                if current_block and current_block.get("type") == "thinking":
                    current_block["signature"] = current_block.get("signature", "") + delta.get("signature", "")
            elif delta.get("type") == "input_json_delta": tool_json_buf += delta.get("partial_json", "")
        elif evt_type == "content_block_stop":
            if current_block:
                if current_block["type"] == "thinking":
                    # Block complete: hand the reasoning to the UI now, while the
                    # reply prose it precedes has not been committed yet.
                    _notify_thinking(sess, current_block.get("thinking", ""))
                if current_block["type"] == "tool_use":
                    try: current_block["input"] = json.loads(tool_json_buf) if tool_json_buf else {}
                    except: current_block["input"] = {"_raw": tool_json_buf}
                content_blocks.append(current_block)
                current_block = None
        elif evt_type == "message_delta":
            delta = evt.get("delta", {})
            stop_reason = delta.get("stop_reason", stop_reason)
            out_usage = evt.get("usage", {})
            _record_usage(out_usage, "messages", sess)
            out_tokens = out_usage.get("output_tokens", 0)
            if out_tokens: print(f"[Output] tokens={out_tokens} stop_reason={stop_reason}")
        elif evt_type == "message_stop": got_message_stop = True
        elif evt_type == "error":
            err = evt.get("error", {})
            emsg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            warn = f"\n\n!!!Error: SSE {emsg}"; break
    if not warn:
        if not got_message_stop and not stop_reason: warn = "\n\n[!!! 流异常中断，未收到完整响应 !!!]"
        elif stop_reason == "max_tokens": warn = "\n\n[!!! Response truncated: max_tokens !!!]"
    if current_block:
        if current_block["type"] == "thinking":
            # Stream broke mid-block (no content_block_stop). The reasoning that
            # did arrive is still worth showing: the alternative is a turn whose
            # thinking silently vanishes on every interruption.
            _notify_thinking(sess, current_block.get("thinking", ""))
        if current_block["type"] == "tool_use":
            try: current_block["input"] = json.loads(tool_json_buf) if tool_json_buf else {}
            except: current_block["input"] = {"_raw": tool_json_buf}
        content_blocks.append(current_block); current_block = None
    if warn:
        print(f"[WARN] {warn.strip()}")
        content_blocks.append({"type": "text", "text": warn}); yield warn
    return content_blocks

def _try_parse_tool_args(raw):
    """Parse tool args string; split concatenated JSON objects like {..}{..} if needed.
    Returns list of parsed dicts."""
    if not raw: return [{}]
    try: return [json.loads(raw)]
    except: pass
    parts = re.split(r'(?<=\})(?=\{)', raw)
    if len(parts) > 1:
        parsed = []
        for p in parts:
            try: parsed.append(json.loads(p))
            except: return [{"_raw": raw}]
        return parsed
    return [{"_raw": raw}]

def _truncation_warning(finish_reason):
    """把 OpenAI 的 finish_reason 翻成上游循环认得的截断哨兵。

    文案必须和 Anthropic 路径（``stop_reason == "max_tokens"`` 那条）逐字节一致：
    ``do_no_tool`` 是靠 ``'max_tokens !!!]' in content[-100:]`` 认出来的，
    认到之后会用「拆成多步」的提示重新生成。换措辞等于让截断重新变成静默失败。
    """
    if finish_reason == "length":
        return "\n\n[!!! Response truncated: max_tokens !!!]"
    if finish_reason == "content_filter":
        # 内容过滤也是截断，但重试同一 payload 没意义，所以用不同措辞：
        # 不命中 do_no_tool 的重试分支，只作为可见的结束说明留在正文里。
        return "\n\n[!!! Response truncated: content_filter !!!]"
    return None

def _parse_openai_sse(resp_lines, api_mode="chat_completions", sess=None):
    """Parse OpenAI SSE stream (chat_completions or responses API).
    Yields text chunks, returns list[content_block].
    content_block: {type:'text', text:str} | {type:'tool_use', id:str, name:str, input:dict}
    """
    content_text = ""
    if api_mode == "responses":
        seen_delta = False; fc_buf = {}; current_fc_idx = None
        reasoning_text = ""; thinking_emitted = False
        # 和 chat_completions 的 finish_reason 对称：循环里只收集终止状态，
        # 循环外统一判定一次并发哨兵，而不是在循环内就地报错。
        # 截断有三个来源，都必须认：
        #   1. response.incomplete + incomplete_details.reason == max_output_tokens
        #   2. response.completed 自身带 status=incomplete（部分网关不发 1）
        #   3. 非流式 response 对象的 incomplete_details.reason
        trunc = None
        for line in resp_lines:
            if not line: continue
            line = line.decode('utf-8', errors='replace') if isinstance(line, bytes) else line
            data_str = _sse_payload(line)
            if data_str is None: continue
            if data_str == "[DONE]": break
            try: evt = json.loads(data_str)
            except: continue
            etype = evt.get("type", "")
            _perr = _provider_error_message(evt)
            if _perr:
                _note_provider_error(sess, _perr)
                if is_context_overflow_error(_perr):
                    raise ContextOverflowError(_perr)
                msg = f"!!!Error: {_perr}"
                content_text += msg; yield msg
                break
            if etype in ("response.failed", "response.incomplete"):
                _resp = evt.get("response") or {}
                _err = _resp.get("error") or {}
                _reason = (_resp.get("incomplete_details") or {}).get("reason")
                _emsg = ((_err.get("message") if isinstance(_err, dict) else None)
                         or _reason or etype)
                # response.incomplete + max_output_tokens 就是「输出被截断」，
                # 与 chat_completions 的 finish_reason=length 同一件事。它不是
                # provider 故障，重试同一 payload 也不会变好，应该走截断哨兵让上层
                # 拆小步重来；报成 !!!Error: 只会被 do_no_tool 当成不可重试的错误。
                _resp_trunc = _truncation_warning(
                    "length" if _reason == "max_output_tokens" else None
                )
                if _resp_trunc and etype == "response.incomplete":
                    trunc = _resp_trunc
                else:
                    msg = f"!!!Error: {_emsg}"
                    content_text += msg; yield msg
                break
            if etype == "response.output_text.delta":
                delta = evt.get("delta", "")
                if delta:
                    # First prose delta: the reasoning block above it is finished.
                    if reasoning_text and not thinking_emitted:
                        thinking_emitted = True
                        _notify_thinking(sess, reasoning_text)
                    seen_delta = True; content_text += delta; yield delta
            elif etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                # Responses API exposes reasoning as a summary stream (what GPT-5
                # class models actually send) plus the raw text stream. Both are
                # reasoning; the summary is the readable one, so concatenating
                # them would duplicate. Prefer whichever arrives.
                part = evt.get("delta", "")
                if part: reasoning_text += part
            elif etype == "response.output_text.done" and not seen_delta:
                text = evt.get("text", "")
                if text:
                    if reasoning_text and not thinking_emitted:
                        thinking_emitted = True
                        _notify_thinking(sess, reasoning_text)
                    content_text += text; yield text
            elif etype == "response.output_item.added":
                item = evt.get("item", {})
                if item.get("type") == "function_call":
                    idx = evt.get("output_index", 0)
                    fc_buf[idx] = {"id": item.get("call_id", item.get("id", "")), "name": item.get("name", ""), "args": ""}
                    current_fc_idx = idx
            elif etype == "response.function_call_arguments.delta":
                idx = evt.get("output_index", current_fc_idx or 0)
                if idx in fc_buf: fc_buf[idx]["args"] += evt.get("delta", "")
            elif etype == "response.function_call_arguments.done":
                idx = evt.get("output_index", current_fc_idx or 0)
                if idx in fc_buf: fc_buf[idx]["args"] = evt.get("arguments", fc_buf[idx]["args"])
            elif etype == "response.completed":
                _resp = evt.get("response") or {}
                usage = _resp.get("usage", {})
                _record_usage(usage, api_mode, sess)
                # Some gateways never send a separate response.incomplete event and
                # instead put the truncation on the terminal response.completed
                # object itself (status=incomplete + incomplete_details.reason).
                # Without this, that variant ends the turn silently — exactly the
                # chat_completions finish_reason bug, just wearing a different hat.
                if _resp.get("status") == "incomplete":
                    _reason = (_resp.get("incomplete_details") or {}).get("reason")
                    _completed_trunc = _truncation_warning(
                        "length" if _reason == "max_output_tokens" else None
                    )
                    if _completed_trunc:
                        trunc = _completed_trunc
                break
        if trunc:
            print(f"[WARN] {trunc.strip()}")
            content_text += trunc; yield trunc
        blocks = []
        if reasoning_text:
            blocks.append({"type": "thinking", "thinking": reasoning_text})
            if not thinking_emitted:
                # Tool-only turn (no prose delta to trigger it above).
                _notify_thinking(sess, reasoning_text)
        if content_text: blocks.append({"type": "text", "text": content_text})
        for idx in sorted(fc_buf):
            fc = fc_buf[idx]
            inps = _try_parse_tool_args(fc["args"])
            for i, inp in enumerate(inps):
                bid = fc["id"] or ''
                if len(inps) > 1: bid = f"{bid}_{i}" if bid else f"split_{i}"
                blocks.append({"type": "tool_use", "id": bid, "name": fc["name"], "input": inp})
        return blocks
    else:
        tc_buf = {}  # index -> {id, name, args}
        reasoning_text = ""
        # chat_completions 的截断信息只出现在 finish_reason 里（"length"），
        # 不像 Anthropic 还有 message_stop 之类的结构性信号。以前这里完全没读
        # finish_reason，于是 max_tokens 截断会被当成正常结束（end_turn）静默吞掉。
        finish_reason = None
        # 推理块只发一次：正常情况下在首个 content delta 之前发出，见循环内的说明。
        thinking_emitted = False
        for line in resp_lines:
            if not line: continue
            line = line.decode('utf-8', errors='replace') if isinstance(line, bytes) else line
            data_str = _sse_payload(line)
            if data_str is None: continue
            if data_str == "[DONE]": break
            try: evt = json.loads(data_str)
            except: continue
            _perr = _provider_error_message(evt)
            if _perr:
                _note_provider_error(sess, _perr)
                if is_context_overflow_error(_perr):
                    raise ContextOverflowError(_perr)
                msg = f"!!!Error: {_perr}"
                content_text += msg; yield msg
                break
            ch = (evt.get("choices") or [{}])[0]
            delta = ch.get("delta") or {}
            # finish_reason 通常只出现在最后一帧（有时还会先给 null 再给真值），
            # 所以只记非空值，避免被后续的 null 覆盖掉。
            if ch.get("finish_reason"):
                finish_reason = ch["finish_reason"]
            # reasoning_content 是标准字段；部分 vLLM/内部端点（如九天 GLM-5.2）
            # 流式思考在 reasoning 字段，回退兼容之。
            delta_reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if delta_reasoning:
                reasoning_text += delta_reasoning
            if delta.get("content"):
                # First content delta: the reasoning block is over. Emit it HERE,
                # not at the end of the stream — the reply text is yielded from
                # this point on and the frontend commits it to Static
                # progressively, so a block delivered afterwards could no longer
                # be placed above it. Providers that interleave reasoning with
                # content (rare; interleaved thinking) get the remainder flushed
                # when the stream ends.
                if reasoning_text and not thinking_emitted:
                    thinking_emitted = True
                    _notify_thinking(sess, reasoning_text)
                text = delta["content"]; content_text += text; yield text
            for tc in (delta.get("tool_calls") or []):
                idx = tc.get("index", 0)
                has_name = bool(tc.get("function", {}).get("name"))
                if idx not in tc_buf:
                    if has_name or not tc_buf: tc_buf[idx] = {"id": tc.get("id") or '', "name": "", "args": ""}
                    else: idx = max(tc_buf)
                if has_name: tc_buf[idx]["name"] = tc["function"]["name"]
                if tc.get("function", {}).get("arguments"): tc_buf[idx]["args"] += tc["function"]["arguments"]
                if tc.get("id") and not tc_buf[idx]["id"]: tc_buf[idx]["id"] = tc["id"]
            usage = evt.get("usage")
            if usage: _record_usage(usage, api_mode, sess)
        warn = _truncation_warning(finish_reason)
        if warn:
            print(f"[WARN] {warn.strip()}")
            content_text += warn; yield warn
        blocks = []
        if reasoning_text:
            blocks.append({"type": "thinking", "thinking": reasoning_text})
            if not thinking_emitted:
                # No content delta arrived (tool-only turn, or a provider that
                # keeps reasoning after the content). Emit now, still before this
                # generator returns, so the UI has it before the turn commits.
                _notify_thinking(sess, reasoning_text)
        if content_text: blocks.append({"type": "text", "text": content_text})
        for idx in sorted(tc_buf):
            tc = tc_buf[idx]
            inps = _try_parse_tool_args(tc["args"])
            for i, inp in enumerate(inps):
                bid = tc["id"] or ''
                if len(inps) > 1: bid = f"{bid}_{i}" if bid else f"split_{i}"
                blocks.append({"type": "tool_use", "id": bid, "name": tc["name"], "input": inp})
        return blocks

def _int_usage(value):
    try: return max(0, int(value or 0))
    except Exception: return 0

def normalize_usage_tokens(usage, api_mode):
    if not usage: return None
    cached = 0
    cache_read = 0
    cache_creation = 0
    if api_mode == 'responses':
        inp = _int_usage(usage.get("input_tokens"))
        out = _int_usage(usage.get("output_tokens"))
        total = _int_usage(usage.get("total_tokens")) or inp + out
        cached = _int_usage((usage.get("input_tokens_details") or {}).get("cached_tokens"))
        cache_read = cached
    elif api_mode == 'chat_completions':
        inp = _int_usage(usage.get("prompt_tokens"))
        out = _int_usage(usage.get("completion_tokens"))
        total = _int_usage(usage.get("total_tokens")) or inp + out
        cached = _int_usage((usage.get("prompt_tokens_details") or {}).get("cached_tokens"))
        cache_read = cached
    elif api_mode == 'messages':
        inp = _int_usage(usage.get("input_tokens"))
        out = _int_usage(usage.get("output_tokens"))
        cache_creation = _int_usage(usage.get("cache_creation_input_tokens"))
        cache_read = _int_usage(usage.get("cache_read_input_tokens"))
        cached = cache_read
        total = inp + out + cache_creation + cache_read
    else:
        return None
    if inp == 0 and out == 0 and total == 0 and cached == 0 and cache_read == 0 and cache_creation == 0: return None
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": total,
        "cached_tokens": cached,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_creation,
    }

def _record_usage(usage, api_mode, sess=None):
    if not usage: return
    normalized = normalize_usage_tokens(usage, api_mode)
    if normalized and sess is not None:
        try:
            if api_mode == 'messages':
                old = getattr(sess, "last_usage_tokens", None) or {}
                inp = normalized["input_tokens"] or _int_usage(old.get("input_tokens"))
                out = normalized["output_tokens"] or _int_usage(old.get("output_tokens"))
                cache_creation = normalized["cache_creation_tokens"] or _int_usage(old.get("cache_creation_tokens"))
                cache_read = normalized["cache_read_tokens"] or _int_usage(old.get("cache_read_tokens"))
                cached = cache_read or normalized["cached_tokens"] or _int_usage(old.get("cached_tokens"))
                total = max(normalized["total_tokens"], inp + out + cache_creation + cache_read)
                normalized = {
                    "input_tokens": inp,
                    "output_tokens": out,
                    "total_tokens": total,
                    "cached_tokens": cached,
                    "cache_read_tokens": cache_read,
                    "cache_creation_tokens": cache_creation,
                }
            sess.last_usage_tokens = normalized
            # Accumulate per-request output tokens. This mirrors the existing
            # cache_stats.record_usage() summation and the message_start(0)
            # + message_delta(final) pattern, so it does not double-count.
            sess.session_output_tokens = (
                int(getattr(sess, 'session_output_tokens', 0) or 0)
                + max(0, int(normalized.get('output_tokens') or 0))
            )
        except Exception: pass
    try:
        record_cache_usage(usage, api_mode, sess)
        trace = format_trace(usage, api_mode)
        if trace:
            print(trace)
    except Exception:
        pass
    
def _parse_openai_json(data, api_mode="chat_completions", sess=None):
    blocks = []
    _perr = _provider_error_message(data)
    if _perr:
        _note_provider_error(sess, _perr)
        if is_context_overflow_error(_perr):
            raise ContextOverflowError(_perr)
        msg = f"!!!Error: {_perr}"
        blocks.append({"type": "text", "text": msg}); yield msg
        return blocks
    if api_mode == "responses":
        _record_usage(data.get("usage") or {}, api_mode, sess)
        # 非流式截断：responses 用 status=incomplete + incomplete_details.reason。
        # 少数网关只给 status，不给 details，那种情况也按截断处理（宁可多提示，
        # 不要静默把半截输出当成完整答案）。
        _reason = (data.get("incomplete_details") or {}).get("reason")
        _is_incomplete = data.get("status") == "incomplete"
        _trunc = _truncation_warning(
            "length" if (_reason == "max_output_tokens" or (_is_incomplete and not _reason)) else None
        )
        for item in (data.get("output") or []):
            if item.get("type") == "reasoning":
                # Non-streaming mirror of the SSE reasoning branches: the summary
                # parts are the readable form; raw reasoning_content is the fallback.
                parts = [
                    p.get("text", "")
                    for p in (item.get("summary") or [])
                    if p.get("type") in ("summary_text", "text") and p.get("text")
                ]
                raw = "\n".join(parts) or "".join(
                    p.get("text", "") for p in (item.get("content") or [])
                    if p.get("type") in ("reasoning_text", "text") and p.get("text")
                )
                if raw:
                    blocks.append({"type": "thinking", "thinking": raw})
                    _notify_thinking(sess, raw)
            elif item.get("type") == "message":
                for p in (item.get("content") or []):
                    if p.get("type") in ("output_text", "text") and p.get("text"):
                        blocks.append({"type": "text", "text": p["text"]}); yield p["text"]
            elif item.get("type") == "function_call":
                try: args = json.loads(item.get("arguments", "")) if item.get("arguments") else {}
                except: args = {"_raw": item.get("arguments", "")}
                blocks.append({"type": "tool_use", "id": item.get("call_id", item.get("id", "")),
                               "name": item.get("name", ""), "input": args})
        if _trunc:
            print(f"[WARN] {_trunc.strip()}")
            blocks.append({"type": "text", "text": _trunc}); yield _trunc
    else:
        _record_usage(data.get("usage") or {}, api_mode, sess)
        _choice = (data.get("choices") or [{}])[0]
        msg = _choice.get("message", {})
        # reasoning_content 是标准字段名；部分 vLLM/内部端点（如九天 GLM-5.2）
        # 把思考放在 reasoning 字段，回退兼容之。
        reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
        if reasoning:
            blocks.append({"type": "thinking", "thinking": reasoning})
            _notify_thinking(sess, reasoning)
        content = msg.get("content", "")
        if content:
            blocks.append({"type": "text", "text": content}); yield content
        for tc in (msg.get("tool_calls") or []):
            fn = tc.get("function", {})
            try: args = json.loads(fn.get("arguments", "")) if fn.get("arguments") else {}
            except: args = {"_raw": fn.get("arguments", "")}
            blocks.append({"type": "tool_use", "id": tc.get("id", ""), "name": fn.get("name", ""), "input": args})
        _trunc = _truncation_warning(_choice.get("finish_reason"))
        if _trunc:
            print(f"[WARN] {_trunc.strip()}")
            blocks.append({"type": "text", "text": _trunc}); yield _trunc
    return blocks

def _stamp_oai_cache_markers(messages, model):
    """Add cache_control to last 2 user messages for Anthropic models via OAI-compatible relay."""
    ml = model.lower()
    if not any(k in ml for k in ('claude', 'anthropic')): return
    user_idxs = [i for i, m in enumerate(messages) if m.get('role') == 'user']
    for idx in user_idxs[-2:]:
        c = messages[idx].get('content')
        if isinstance(c, str):
            messages[idx] = {**messages[idx], 'content': [{'type': 'text', 'text': c, 'cache_control': {'type': 'ephemeral'}}]}
        elif isinstance(c, list) and c:
            c = list(c); c[-1] = dict(c[-1], cache_control={'type': 'ephemeral'})
            messages[idx] = {**messages[idx], 'content': c}

# --- HTTP connection reuse ------------------------------------------------
#
# requests.post() builds a throwaway Session per call, so every LLM request paid
# a fresh TCP + TLS handshake. Pi keeps a pooled undici dispatcher
# (http-dispatcher.ts) for exactly this reason. One pooled Session per backend
# is enough: a backend's requests are already serialised by its own lock, and
# the pool still covers the retry worker threads.
_HTTP_POOL_LOCK = threading.Lock()
_HTTP_POOL_CONNECTIONS = 8
_HTTP_POOL_MAXSIZE = 16


def _get_http_session(sess):
    """Return a pooled requests.Session for this backend, creating it once."""
    session = getattr(sess, "_http_session", None)
    if session is not None:
        return session
    with _HTTP_POOL_LOCK:
        session = getattr(sess, "_http_session", None)
        if session is not None:
            return session
        req = _ensure_requests()
        session = req.Session()
        adapter = req.adapters.HTTPAdapter(
            pool_connections=_HTTP_POOL_CONNECTIONS,
            pool_maxsize=_HTTP_POOL_MAXSIZE,
            max_retries=0,  # _stream_with_retry owns the retry policy.
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        sess._http_session = session
        return session


def close_http_session(sess):
    """Drop a backend's pooled connections (used on shutdown and in tests)."""
    session = getattr(sess, "_http_session", None)
    if session is None:
        return
    try:
        session.close()
    except Exception:
        pass
    try:
        sess._http_session = None
    except Exception:
        pass


def _notify_retry_status(sess, payload):
    """Tell the frontend about a retry without putting it into the conversation.

    Mirrors CC's ``onRetryStatus`` (m0591:132618): the banner is transient UI, the
    transcript only ever sees the final error. A frontend that does not set the
    callback keeps the old behaviour.
    """
    callback = getattr(sess, "on_retry_status", None)
    if not callable(callback):
        return
    try:
        callback(payload)
    except Exception:
        pass


def _notify_thinking(sess, text):
    """Hand one finished reasoning block to the frontend, out of band.

    Reasoning never goes through the yielded text stream. ``chat()``'s yield
    contract is "display text", and a thinking block is not part of the reply
    body — mixing it in would put raw reasoning into the transcript, tool
    progress and every compaction summary. The parsed blocks already carry it
    (``MockResponse.thinking``), so the only missing piece was a way to reach the
    UI *while the turn is still running*: the reply text is committed to
    ``<Static>`` in segments as it streams, so a block delivered after the turn
    could not be inserted above it any more.

    Sent on block completion rather than per delta: a partial block has no
    meaningful boundary, and the frontend renders one collapsible row per block
    (matching how ``thinking`` is stored in the transcript).
    """
    if not text or not str(text).strip():
        return
    callback = getattr(sess, "on_thinking", None)
    if not callable(callback):
        return
    try:
        callback({"text": str(text)})
    except Exception:
        pass


def _short_error_body(body, limit=160):
    """First line of an error body, capped — a raw nginx HTML page is not a message."""
    text = " ".join(str(body or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _stream_with_retry(sess, url, headers, payload, parse_fn):
    cancel_event = getattr(sess, "_cancel_event", None)
    _RETRYABLE = {408, 409, 425, 429, 500, 502, 503, 504, 529}
    def _delay(headers, attempt):
        try: ra = float((headers or {}).get("retry-after"))
        except: ra = None
        return max(0.5, ra if ra is not None else min(30.0, 1.5 * (2 ** attempt)))
    def _cancelled():
        return bool(cancel_event and cancel_event.is_set())
    def _cancel_wait(delay):
        if cancel_event is not None: return cancel_event.wait(delay)
        time.sleep(delay); return False
    def _close_active():
        close = getattr(sess, "_close_active_response", None)
        if close: close()
    def _request_once(outq):
        streamed = False; active = None
        try:
            http = _get_http_session(sess)
            http.proxies = sess.proxies
            http.verify = sess.verify
            with http.post(url, headers=headers, json=payload, stream=sess.stream,
                           timeout=(sess.connect_timeout, sess.read_timeout)) as r:
                active = r
                set_active = getattr(sess, "_set_active_response", None)
                if set_active: set_active(r)
                if _cancelled():
                    outq.put(("cancelled",)); return
                if r.status_code >= 400:
                    if r.status_code in _RETRYABLE and attempt < sess.max_retries:
                        outq.put(("retry_http", r.status_code, dict(r.headers or {}))); return
                    try: body = _short_error_body(r.text)
                    except: body = ""
                    err = f"!!!Error: HTTP {r.status_code}" + (f": {body}" if body else "")
                    # Fatal, not a stream chunk: the loop must not mistake this for
                    # the reconnected stream's first token (that would clear the
                    # retry banner and then dump the error under it).
                    outq.put(("fatal", err)); return
                gen = parse_fn(r)
                try:
                    while True:
                        chunk = next(gen)
                        if _cancelled():
                            outq.put(("cancelled",)); return
                        streamed = True; outq.put(("chunk", chunk))
                except StopIteration as e:
                    outq.put(("done", e.value or [])); return
        except (_ensure_requests().Timeout, _ensure_requests().ConnectionError) as e:
            outq.put(("retry_error", e, streamed))
        except Exception as e:
            if _cancelled(): outq.put(("cancelled",)); return
            outq.put(("error", e, streamed))
        finally:
            clear_active = getattr(sess, "_clear_active_response", None)
            if clear_active and active is not None: clear_active(active)
    retried = False
    for attempt in range(sess.max_retries + 1):
        if _cancelled(): return []
        outq = queue.Queue()
        worker = threading.Thread(target=_request_once, args=(outq,), daemon=True, name=f"ga-llm-request-{attempt}")
        worker.start()
        while True:
            if _cancelled():
                _close_active(); return []
            try: item = outq.get(timeout=0.1)
            except queue.Empty: continue
            kind = item[0]
            if kind == "chunk":
                if _cancelled():
                    _close_active(); return []
                if retried:
                    retried = False
                    _notify_retry_status(sess, {"kind": "recovered"})
                yield item[1]
            elif kind == "done":
                if retried:
                    _notify_retry_status(sess, {"kind": "recovered"})
                return item[1]
            elif kind == "cancelled":
                return []
            elif kind == "retry_http":
                _, status, retry_headers = item
                d = _delay(retry_headers, attempt)
                retried = True
                print(f"[LLM Retry] HTTP {status}, retry in {d:.1f}s ({attempt+1}/{sess.max_retries+1})")
                _notify_retry_status(sess, {
                    "kind": "retrying", "status": int(status),
                    "attempt": attempt + 1, "max_retries": int(sess.max_retries),
                    "delay_ms": int(d * 1000),
                })
                if _cancel_wait(d): _close_active(); return []
                break
            elif kind == "retry_error":
                _, exc, _streamed = item
                err = f"!!!Error: {type(exc).__name__}"
                if attempt < sess.max_retries:
                    d = _delay(None, attempt)
                    retried = True
                    print(f"[LLM Retry] {type(exc).__name__}, retry in {d:.1f}s ({attempt+1}/{sess.max_retries+1})")
                    _notify_retry_status(sess, {
                        "kind": "retrying", "status": 0,
                        "attempt": attempt + 1, "max_retries": int(sess.max_retries),
                        "delay_ms": int(d * 1000), "error": type(exc).__name__,
                    })
                    if _cancel_wait(d): _close_active(); return []
                    break
                yield err; return [{"type": "text", "text": err}]
            elif kind == "fatal":
                err = item[1]
                yield err; return [{"type": "text", "text": err}]
            elif kind == "error":
                _, exc, streamed = item
                err = f"\n\n[!!! 流异常中断 {type(exc).__name__}: {exc} !!!]" if streamed else f"!!!Error: {type(exc).__name__}: {exc}"
                yield err; return [{"type": "text", "text": err}]

def _openai_stream(sess, messages):
    model, api_mode = sess.model, sess.api_mode
    ml = model.lower()
    temperature = sess.temperature
    if 'kimi' in ml or 'moonshot' in ml: temperature = 1
    elif 'minimax' in ml: temperature = max(0.01, min(temperature, 1.0))  # MiniMax requires temp in (0, 1]
    headers = {"Authorization": f"Bearer {sess.api_key}", "Content-Type": "application/json", "Accept": "text/event-stream"}
    if api_mode == "responses":
        url = auto_make_url(sess.api_base, "responses")
        payload = {"model": model, "input": _to_responses_input(messages), "stream": sess.stream, 
                   "prompt_cache_key": _RESP_CACHE_KEY, "instructions": sess.system or "You are an Omnipotent Executor."}
        if sess.reasoning_effort: payload["reasoning"] = {"effort": sess.reasoning_effort}
        if sess.max_tokens: payload["max_output_tokens"] = sess.max_tokens
    else:
        url = auto_make_url(sess.api_base, "chat/completions")
        if sess.system: messages = [{"role": "system", "content": sess.system}] + messages
        _stamp_oai_cache_markers(messages, model)
        payload = {"model": model, "messages": messages, "stream": sess.stream}
        if sess.stream: payload["stream_options"] = {"include_usage": True}
        if temperature != 1: payload["temperature"] = temperature
        if sess.max_tokens: payload["max_completion_tokens" if ml.startswith(("gpt-5", "o1", "o2", "o3", "o4")) else "max_tokens"] = sess.max_tokens
        if sess.reasoning_effort: payload["reasoning_effort"] = sess.reasoning_effort
    tools = getattr(sess, 'tools', None)
    if tools: payload["tools"] = _prepare_oai_tools(tools, api_mode)
    if sess.service_tier: payload["service_tier"] = sess.service_tier
    parse_fn = (lambda r: _parse_openai_sse(r.iter_lines(), api_mode, sess)) if sess.stream else (lambda r: _parse_openai_json(r.json(), api_mode, sess))
    return (yield from _stream_with_retry(sess, url, headers, payload, parse_fn))
        
def _prepare_oai_tools(tools, api_mode="chat_completions"):
    if api_mode == "responses":
        resp_tools = []
        for t in tools:
            if t.get("type") == "function" and "function" in t:
                rt = {"type": "function"}; rt.update(t["function"])
                resp_tools.append(rt)
            else: resp_tools.append(t)
        return resp_tools
    return tools

def _to_responses_input(messages):
    result, pending = [], []
    for msg in messages:
        role = str(msg.get("role", "user")).lower()
        if role == "tool":
            cid = msg.get("tool_call_id") or (pending.pop(0) if pending else f"call_{uuid.uuid4().hex[:8]}")
            result.append({"type": "function_call_output", "call_id": cid, "output": msg.get("content", "")})
            continue
        if role not in ["user", "assistant", "system", "developer"]: role = "user"
        if role == "system": role = "developer"  # Responses API uses 'developer' instead of 'system'
        content = msg.get("content", "")
        text_type = "output_text" if role == "assistant" else "input_text"
        parts = []
        if isinstance(content, str):
            if content: parts.append({"type": text_type, "text": content})
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict): continue
                ptype = part.get("type")
                if ptype == "text":
                    text = part.get("text", "")
                    if text: parts.append({"type": text_type, "text": text})
                elif ptype == "image_url":
                    url = (part.get("image_url") or {}).get("url", "")
                    if url and role != "assistant": parts.append({"type": "input_image", "image_url": url})
                elif ptype == "image":
                    src = part.get("source") or {}
                    if src.get("type") == "base64" and src.get("data") and role != "assistant":
                        mt = src.get("media_type") or "image/png"
                        parts.append({"type": "input_image", "image_url": f"data:{mt};base64,{src.get('data', '')}"})
        if len(parts) == 0: parts = [{"type": text_type, "text": str(content) if not isinstance(content, list) else '[empty]'}]
        result.append({"role": role, "content": parts})
        pending = []
        for tc in (msg.get("tool_calls") or []):
            f = tc.get("function", {})
            cid = tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"
            pending.append(cid)
            result.append({"type": "function_call", "call_id": cid, "name": f.get("name", ""), "arguments": f.get("arguments", "")})
    return result


def _msgs_claude2oai(messages):
    result = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": str(content)}]
        if role == "assistant":
            text_parts, tool_calls, reasoning = [], [], ""
            for b in blocks:
                if not isinstance(b, dict): continue
                if b.get("type") == "thinking" and b.get("thinking"): reasoning = b["thinking"]
                elif b.get("type") == "text" and b.get("text"): text_parts.append({"type": "text", "text": b.get("text", "")})
                elif b.get("type") == "tool_use":
                    tool_calls.append({
                        "id": b.get("id") or '', "type": "function",
                        "function": {"name": b.get("name", ""), "arguments": json.dumps(b.get("input", {}), ensure_ascii=False)}
                    })
            m = {"role": "assistant"}
            if reasoning: m["reasoning_content"] = reasoning
            if text_parts: m["content"] = text_parts
            elif not tool_calls: m["content"] = "."
            if tool_calls: m["tool_calls"] = tool_calls
            result.append(m)
        elif role == "user":
            text_parts = []
            for b in blocks:
                if not isinstance(b, dict): continue
                if b.get("type") == "tool_result":
                    if text_parts:
                        result.append({"role": "user", "content": text_parts})
                        text_parts = []
                    tr = b.get("content", "")
                    if isinstance(tr, list):
                        tr = "\n".join(x.get("text", "") for x in tr if isinstance(x, dict) and x.get("type") == "text")
                    result.append({"role": "tool", "tool_call_id": b.get("tool_use_id") or '', "content": tr if isinstance(tr, str) else str(tr)})
                elif b.get("type") == "image":
                    src = b.get("source") or {}
                    if src.get("type") == "base64" and src.get("data"):
                        text_parts.append({"type": "image_url", "image_url": {"url": f"data:{src.get('media_type', 'image/png')};base64,{src.get('data', '')}"}})
                elif b.get("type") == "image_url": text_parts.append(b)
                elif b.get("type") == "text" and b.get("text"): text_parts.append({"type": "text", "text": b.get("text", "")})
            if text_parts:
                if all(p.get("type") == "text" for p in text_parts):
                    result.append({"role": "user", "content": "\n".join(p.get("text", "") for p in text_parts)})
                else:
                    result.append({"role": "user", "content": text_parts})
        else: result.append(msg)
    return result


class BaseSession:
    def __init__(self, cfg):
        self.api_key = cfg['apikey']
        self.api_base = cfg['apibase'].rstrip('/')
        self.model = cfg.get('model', '')
        self.context_win = cfg.get('context_win', DEFAULT_CONTEXT_WIN)
        # 两道压缩线（token 口径，对齐 Codex 90%/95%）。配置层（to_legacy_cfg）会直接
        # 派生好写入 cfg；直接喂 legacy cfg 的老路径则从 context_win 兜底派生，行为等价。
        #   auto_compact_tokens 软线：摘要式压缩触发（保留信息，ink 前端用）
        #   hard_limit_tokens   硬线：裁剪兜底触发（丢最旧消息，所有前端的安全网）
        self.auto_compact_tokens = int(cfg.get('auto_compact_tokens') or round(self.context_win * 0.90))
        self.hard_limit_tokens = int(cfg.get('hard_limit_tokens') or round(self.context_win * 0.95))
        # 自动压缩总开关（对齐 Claude Code 的 DISABLE_AUTO_COMPACT）。False 时软线摘要
        # 与硬线裁剪都跳过；手动 /compact 不受此开关影响，仍可触发。
        self.auto_compact_enabled = bool(cfg.get('auto_compact_enabled', True))
        self.history = []
        # RLock: compaction temporarily swaps history while calling ask(), which
        # itself takes this lock; a plain Lock would deadlock there.
        self.lock = threading.RLock()
        self.system = ""
        self.name = cfg.get('name', self.model)
        proxy = cfg.get('proxy')
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.max_retries = max(0, int(cfg.get('max_retries', 4)))
        self.verify = cfg.get('verify', True)
        self.stream = cfg.get('stream', True)
        # 流式读超时默认 180s（兼容深度推理/大上下文首字 TTFT，避免 30s 误杀思考中的模型）
        default_ct, default_rt = (5, 180) if self.stream else (10, 240)
        self.connect_timeout = max(1, int(cfg.get('timeout', default_ct)))
        self.read_timeout = max(5, int(cfg.get('read_timeout', default_rt)))
        def _enum(key, valid):
            v = cfg.get(key); v = None if v is None else str(v).strip().lower()
            return v if not v or v in valid else print(f"[WARN] Invalid {key} {v!r}, ignored.")
        # Model-specific capability validation is owned by llm_config/agentmain.
        # Keep the wire layer lossless so future or provider-specific advertised
        # levels (for example max/ultra) are not discarded here.
        raw_reasoning_effort = cfg.get('reasoning_effort')
        if raw_reasoning_effort is None:
            self.reasoning_effort = None
        else:
            normalized_reasoning_effort = str(raw_reasoning_effort).strip().lower()
            self.reasoning_effort = normalized_reasoning_effort or None
        self.service_tier = _enum('service_tier', {'auto', 'default', 'priority', 'flex'})
        self.thinking_type = _enum('thinking_type', {'adaptive', 'enabled', 'disabled'})
        self.thinking_budget_tokens = cfg.get('thinking_budget_tokens')
        mode = str(cfg.get('api_mode', 'chat_completions')).strip().lower().replace('-', '_')
        self.api_mode = 'responses' if mode in ('responses', 'response') else 'chat_completions'
        self.temperature = cfg.get('temperature', 1)
        self.max_tokens = cfg.get('max_tokens')
        self.last_usage_tokens = None
        # Session-level cumulative OUTPUT tokens (mirrors CC costLedger
        # totalOutputTokens -> Th()); used by goal metadata "tokens spent".
        self.session_output_tokens = 0
        # Frontend hook for the transient "retrying n/m" banner (CC onRetryStatus).
        # None means "no UI attached": retries stay invisible, as before.
        self.on_retry_status = None
        # Frontend hook for live reasoning blocks (see _notify_thinking). Kept
        # separate from on_retry_status because it carries content, not status.
        self.on_thinking = None
        self._init_cancel_state()
    def _init_cancel_state(self):
        self._cancel_event = threading.Event()
        self._active_response = None
        self._request_lock = threading.Lock()
    def reset_cancel(self):
        self._cancel_event = threading.Event()
    def is_cancelled(self):
        return self._cancel_event.is_set()
    def _set_active_response(self, response):
        with self._request_lock:
            self._active_response = response
    def _clear_active_response(self, response):
        with self._request_lock:
            if self._active_response is response:
                self._active_response = None
    def _close_active_response(self):
        with self._request_lock:
            response = self._active_response
        if response is not None:
            try: response.close()
            except Exception: pass
    def cancel_current_request(self):
        self._cancel_event.set()
        self._close_active_response()
    def _apply_claude_thinking(self, payload):
        if self.thinking_type:
            thinking = {"type": self.thinking_type}
            if self.thinking_type == 'enabled':
                if self.thinking_budget_tokens is None: print("[WARN] thinking_type='enabled' requires thinking_budget_tokens, ignored.")
                else:
                    thinking["budget_tokens"] = self.thinking_budget_tokens; payload["thinking"] = thinking
            else: payload["thinking"] = thinking
        if self.reasoning_effort:
            effort = {'low': 'low', 'medium': 'medium', 'high': 'high', 'max': 'max', 'xhigh': 'xhigh'}.get(self.reasoning_effort)
            if effort: payload["output_config"] = {"effort": effort}
            else: print(f"[WARN] reasoning_effort {self.reasoning_effort!r} is unsupported for Claude output_config.effort, ignored.")
    def ask(self, prompt):
        def _ask_gen():
            with self.lock:
                self.history.append({"role": "user", "content": [{"type": "text", "text": prompt}]})
                from genericagent.llm.history_projection import NativeHistoryProjection
                if not hasattr(self, '_history_projection'):
                    self._history_projection = NativeHistoryProjection()
                request_history = self._history_projection.clone_all(self.history)
            if self.auto_compact_enabled:
                trim_messages_history(request_history, self.hard_limit_tokens, self.last_usage_tokens, owner=self)
            messages = self.make_messages(request_history)
            content_blocks = None; content = ''
            gen = self.raw_ask(messages)
            try:
                while True: chunk = next(gen); content += chunk; yield chunk
            except StopIteration as e: content_blocks = e.value or []
            if len(content_blocks) > 1: print(f"[DEBUG BaseSession.ask] content_blocks: {content_blocks}")
            for block in (content_blocks or []):
                if block.get('type', '') == 'tool_use':
                    tu = {'name': block.get('name', ''), 'arguments': block.get('input', {})}
                    yield f'<tool_use>{json.dumps(tu, ensure_ascii=False)}</tool_use>'
            if content.strip() and not content.startswith("!!!Error:"): self.history.append({"role": "assistant", "content": [{"type": "text", "text": content}]})
        return _ask_gen() if self.stream else ''.join(list(_ask_gen()))

def _keep_claude_block(b): return not isinstance(b, dict) or b.get("type") != "thinking" or b.get("signature")
def _drop_unsigned_thinking(messages):
    for m in messages:
        c = m.get("content")
        if isinstance(c, list): m["content"] = [b for b in c if _keep_claude_block(b)]
    return messages

def _ensure_thinking_blocks(messages, model):
    """deepseek needs thinking in history!"""
    if 'deepseek' not in model.lower(): return messages
    for m in messages:
        if m.get("role") != "assistant": continue
        c = m.get("content")
        if not isinstance(c, list): continue
        has_thinking = any(isinstance(b, dict) and b.get("type") == "thinking" for b in c)
        if not has_thinking: m["content"] = [{"type": "thinking", "thinking": "...", "signature": "placeholder"}, *c]
    return messages

class ClaudeSession(BaseSession):
    def raw_ask(self, messages):
        messages = _fix_messages(messages)
        if self.max_tokens is None: self.max_tokens = 8192
        headers = {"x-api-key": self.api_key, "Content-Type": "application/json", "anthropic-version": "2023-06-01", "anthropic-beta": "prompt-caching-2024-07-31"}
        payload = {"model": self.model, "messages": messages, "max_tokens": self.max_tokens, "stream": self.stream}
        if self.temperature != 1: payload["temperature"] = self.temperature
        self._apply_claude_thinking(payload)
        if self.system: payload["system"] = [{"type": "text", "text": self.system, "cache_control": {"type": "persistent"}}]
        url = auto_make_url(self.api_base, "messages")
        parse_fn = (lambda r: _parse_claude_sse(r.iter_lines(), self)) if self.stream else (lambda r: _parse_claude_json(r.json(), self))
        return (yield from _stream_with_retry(self, url, headers, payload, parse_fn))
    def make_messages(self, raw_list):
        msgs = _drop_unsigned_thinking([{"role": m['role'], "content": _content_blocks(m['content'])} for m in raw_list])
        user_idxs = [i for i, m in enumerate(msgs) if m['role'] == 'user']
        for idx in user_idxs[-2:]:
            msgs[idx]["content"][-1] = dict(msgs[idx]["content"][-1], cache_control={"type": "ephemeral"})
        return msgs

class LLMSession(BaseSession):
    def raw_ask(self, messages): return (yield from _openai_stream(self, messages))
    def make_messages(self, raw_list): return _msgs_claude2oai(_fix_messages(raw_list))

def _content_blocks(content):
    """Normalize a message's content to a fresh list of blocks.

    History rows do not all arrive as block lists: subagent resume writes
    `{"role": "user", "content": "<text>"}` (SubagentTranscriptStore.build_resume_context),
    and `list("text")` would shred that into one block per character — which then made
    cache_control stamping raise `dict('s', cache_control=...)`. Copy, don't iterate.
    """
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return list(content)
    if isinstance(content, dict):
        return [content]
    return [{"type": "text", "text": str(content)}]


def _fix_messages(messages):
    """修复 messages 符合 Claude API：交替、tool_use/tool_result 配对"""
    if not messages: return messages
    _wrap = lambda c: c if isinstance(c, list) else [{"type": "text", "text": str(c)}]
    # 先把 str content 统一成 block list：resume 写出的 _history.json 就是 str content，
    # 下游 raw_ask 的 cache_control 打标假定 block list，str 会被逐字符拆开后炸掉。
    messages = [{**m, 'content': _content_blocks(m.get('content'))} for m in messages]
    fixed = []
    for m in messages:
        if fixed and m['role'] == fixed[-1]['role']:
            fixed[-1] = {**fixed[-1], 'content': _wrap(fixed[-1]['content']) + [{"type": "text", "text": "\n"}] + _wrap(m['content'])}; continue
        if fixed and fixed[-1]['role'] == 'assistant' and m['role'] == 'user':
            uses = [b.get('id') for b in fixed[-1].get('content', []) if isinstance(b, dict) and b.get('type') == 'tool_use' and b.get('id')]
            has = {b.get('tool_use_id') for b in _wrap(m['content']) if isinstance(b, dict) and b.get('type') == 'tool_result'}
            miss = [uid for uid in uses if uid not in has]
            if miss: m = {**m, 'content': [{"type": "tool_result", "tool_use_id": uid, "content": "(error)"} for uid in miss] + _wrap(m['content'])}
            orphan = has - set(uses)
            if orphan: m = {**m, 'content': [{"type":"text","text":str(b.get('content',''))} if isinstance(b,dict) and b.get('type')=='tool_result' and b.get('tool_use_id') in orphan else b for b in _wrap(m['content'])]}
        fixed.append(m)
    while fixed and fixed[0]['role'] != 'user': fixed.pop(0)
    return fixed

class NativeClaudeSession(BaseSession):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.fake_cc_system_prompt = cfg.get("fake_cc_system_prompt", False)
        self.user_agent = cfg.get("user_agent", "claude-cli/2.1.113 (external, cli)")
        self._session_id = str(uuid.uuid4())
        self._account_uuid = str(uuid.uuid4())
        self._device_id = uuid.uuid4().hex + uuid.uuid4().hex[:32]
        self.tools = None
    def raw_ask(self, messages):
        messages = _ensure_thinking_blocks(_drop_unsigned_thinking(_fix_messages(messages)), self.model)
        if self.max_tokens is None: self.max_tokens = 8192
        model = self.model
        beta_parts = ["claude-code-20250219", "interleaved-thinking-2025-05-14", "redact-thinking-2026-02-12", "prompt-caching-scope-2026-01-05"]
        if "[1m]" in model.lower():
            beta_parts.insert(1, "context-1m-2025-08-07"); model = model.replace("[1m]", "").replace("[1M]", "")
        headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01",
            "anthropic-beta": ",".join(beta_parts), "anthropic-dangerous-direct-browser-access": "true",
            "user-agent": self.user_agent, "x-app": "cli"}
        if self.api_key.startswith("sk-ant-"): headers["x-api-key"] = self.api_key
        else: headers["authorization"] = f"Bearer {self.api_key}"
        payload = {"model": model, "messages": messages, "max_tokens": self.max_tokens, "stream": self.stream}
        if self.temperature != 1: payload["temperature"] = self.temperature
        self._apply_claude_thinking(payload)
        payload["metadata"] = {"user_id": json.dumps({"device_id": self._device_id, "account_uuid": self._account_uuid, "session_id": self._session_id}, separators=(',', ':'))}
        if self.tools:
            cache_key = id(self.tools), len(self.tools)
            cached = getattr(self, "_claude_tools_cache", None)
            if cached and cached[0] == cache_key:
                claude_tools = cached[1]
            else:
                claude_tools = openai_tools_to_claude(self.tools)
                self._claude_tools_cache = (cache_key, claude_tools)
            tools = [dict(t) for t in claude_tools]; tools[-1]["cache_control"] = {"type": "ephemeral"}
            payload["tools"] = tools
        else: print("[ERROR] No tools provided for this session.")
        payload['system'] = [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude.", "cache_control": {"type": "ephemeral"}}]
        if self.system:
            if self.fake_cc_system_prompt: messages[0]["content"].insert(0, {"type": "text", "text": self.system})
            else: payload["system"] = [{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}]
        user_idxs = [i for i, m in enumerate(messages) if m['role'] == 'user']
        for idx in user_idxs[-2:]:
            messages[idx] = {**messages[idx], "content": list(messages[idx]["content"])}
            messages[idx]["content"][-1] = dict(messages[idx]["content"][-1], cache_control={"type": "ephemeral"})
        url = auto_make_url(self.api_base, "messages") + '?beta=true'
        parse_fn = (lambda r: _parse_claude_sse(r.iter_lines(), self)) if self.stream else (lambda r: _parse_claude_json(r.json(), self))
        return (yield from _stream_with_retry(self, url, headers, payload, parse_fn))

    def ask(self, msg):
        assert type(msg) is dict
        with self.lock:
            self.history.append(msg)
            proj_mode = os.environ.get('GA_HISTORY_PROJECTION')
            from genericagent.llm.history_projection import NativeHistoryProjection
            if not hasattr(self, '_history_projection'):
                self._history_projection = NativeHistoryProjection()
            request_history = None
            if proj_mode == 'incremental':
                request_history = self._history_projection.normalize(self.history, preserve_strings=True)
                if request_history is None:
                    request_history = copy.deepcopy(self.history)
            elif proj_mode == 'full':
                request_history = copy.deepcopy(self.history)
            else:
                request_history = self._history_projection.clone_all(self.history)
        if self.auto_compact_enabled:
            trim_messages_history(request_history, self.hard_limit_tokens, self.last_usage_tokens, owner=self)
        messages = [{"role": m["role"], "content": _content_blocks(m["content"])} for m in request_history]
        content_blocks = None
        gen = self.raw_ask(messages)
        try:
            while True: yield next(gen)
        except StopIteration as e: content_blocks = e.value or []
        if content_blocks and (_injected := _ensure_text_block(content_blocks)): yield _injected
        if content_blocks and not (len(content_blocks) == 1 and content_blocks[0].get("text", "").startswith("!!!Error:")):
            self.history.append({"role": "assistant", "content": content_blocks})
        text_parts = [b["text"] for b in content_blocks if b.get("type") == "text"]
        content = "\n".join(text_parts).strip()
        tool_calls = [MockToolCall(b["name"], b.get("input", {}), id=b.get("id", "")) for b in content_blocks if b.get("type") == "tool_use"]
        if not tool_calls: tool_calls, content = _parse_text_tool_calls(content)
        thinking_parts = [b["thinking"] for b in content_blocks if b.get("type") == "thinking"]
        thinking = "\n".join(thinking_parts).strip()
        if not thinking:
            think_pattern = r"<think(?:ing)?>(.*?)</think(?:ing)?>"
            think_match = re.search(think_pattern, content, re.DOTALL)
            if think_match:
                thinking = think_match.group(1).strip()
                content = re.sub(think_pattern, "", content, flags=re.DOTALL)
        # 让截断在 stop_reason 上也可见，而不是永远报 end_turn。
        # Anthropic 原生路径由 message_delta 的 stop_reason 直接给出 max_tokens；
        # OpenAI 两条 wire 之前没有等价信号，这里从解析层追加的哨兵块反推。
        stop_reason = "end_turn"
        for b in content_blocks:
            txt = b.get("text") or ""
            if "Response truncated: max_tokens" in txt:
                stop_reason = "max_tokens"; break
            if "Response truncated: content_filter" in txt:
                stop_reason = "content_filter"; break
        return MockResponse(thinking, content, tool_calls, str(content_blocks),
                            stop_reason=stop_reason)

class NativeOAISession(NativeClaudeSession):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.native_image_input = bool(cfg.get("native_image_input", False))
        self.native_tools = bool(cfg.get("native_tools", True))

    def raw_ask(self, messages):
        messages = _fix_messages(messages)
        messages = _ensure_thinking_blocks(messages, self.model)
        return (yield from _openai_stream(self, _msgs_claude2oai(messages)))

def openai_tools_to_claude(tools):
    """[{type:'function', function:{name,description,parameters}}] → [{name,description,input_schema}]."""
    result = []
    for t in tools:
        if 'input_schema' in t: result.append(t); continue  # 已是claude格式
        fn = t.get('function', t)
        result.append({'name': fn['name'], 'description': fn.get('description', ''),
            'input_schema': fn.get('parameters', {'type': 'object', 'properties': {}})})
    return result

class MockFunction:
    def __init__(self, name, arguments): self.name, self.arguments = name, arguments  
         
class MockToolCall:
    def __init__(self, name, args, id=''):
        arg_str = json.dumps(args, ensure_ascii=False) if isinstance(args, (dict, list)) else (args or '{}')
        self.function = MockFunction(name, arg_str); self.id = id

class MockResponse:
    def __init__(self, thinking, content, tool_calls, raw, stop_reason='end_turn'):
        self.thinking = thinking; self.content = content          
        self.tool_calls = tool_calls; self.raw = raw
        self.stop_reason = 'tool_use' if tool_calls else stop_reason
    def __repr__(self):    
        return f"<MockResponse thinking={bool(self.thinking)}, content='{self.content}', tools={bool(self.tool_calls)}>"

class ToolClient:
    def __init__(self, backend, auto_save_tokens=True):
        self.backend = backend
        self.auto_save_tokens = auto_save_tokens
        self.last_tools = ''
        self.name = self.backend.name
        self.total_cd_tokens = 0
        self.log_path = None
    def reset_cancel(self):
        if hasattr(self.backend, 'reset_cancel'): self.backend.reset_cancel()
    def cancel_current_request(self):
        if hasattr(self.backend, 'cancel_current_request'): self.backend.cancel_current_request()

    def chat(self, messages, tools=None):
        tools = json.loads(json.dumps(tools, ensure_ascii=False)) if tools else tools
        for t in tools or []:
            f = t.get('function', {})
            if f.get('name') == 'file_write':
                props = f.get('parameters', {}).get('properties', {})
                props.pop('content', None)
                extra = '. Content must be placed in <file_content> tags in reply body, not in args'
                if extra not in f.get('description', ''): f['description'] = f.get('description', '') + extra
                break
        full_prompt = self._build_protocol_prompt(messages, tools)
        print("Full prompt length:", len(full_prompt), 'chars')
        gen = self.backend.ask(full_prompt)
        _write_llm_log('Prompt', full_prompt, self.log_path)
        raw_text = ''
        for chunk in gen:
            raw_text += chunk; yield chunk
        _write_llm_log('Response', raw_text, self.log_path)
        return self._parse_mixed_response(raw_text)

    def _prepare_tool_instruction(self, tools):
        tool_instruction = ""
        if not tools: return tool_instruction
        tools_json = json.dumps(tools, ensure_ascii=False, separators=(',', ':'))
        _en = os.environ.get('GA_LANG') == 'en'
        if _en:
            tool_instruction = f"""
### Interaction Protocol (must follow strictly, always in effect)
Follow these steps to think and act:
1. **Think**: Analyze the current situation and strategy inside `<thinking>` tags.
2. **Summarize**: Output a minimal one-line (<30 words) physical snapshot in `<summary>`: new info from last tool result + current tool call intent. This goes into long-term working memory. Must contain real information, no filler.
3. **Act**: If you need to call tools, output one or more **<tool_use> blocks** after your reply, then stop.
"""
        else:
            tool_instruction = f"""
### 交互协议 (必须严格遵守，持续有效)
请按照以下步骤思考并行动：
1. **思考**: 在 `<thinking>` 标签中先进行思考，分析现状和策略。
2. **总结**: 在 `<summary>` 中输出*极为简短*的高度概括的单行（<30字）物理快照，包括上次工具调用结果产生的新信息+本次工具调用意图。此内容将进入长期工作记忆，记录关键信息，严禁输出无实际信息增量的描述。
3. **行动**: 如需调用工具，请在回复正文之后输出一个（或多个）**<tool_use>块**，然后结束。
"""
        tool_instruction += f'\nFormat: ```<tool_use>{{"name": "tool_name", "arguments": {{...}}}}</tool_use>```\n\n### Tools (mounted, always in effect):\n{tools_json}\n'
        if self.auto_save_tokens and self.last_tools == tools_json:
            tool_instruction = "\n### Tools: still active, **ready to call**. Protocol unchanged.\n" if _en else "\n### 工具库状态：持续有效（code_run/file_read等），**可正常调用**。调用协议沿用。\n"
        else: self.total_cd_tokens = 0
        self.last_tools = tools_json
        return tool_instruction

    def _build_protocol_prompt(self, messages, tools):
        system_content = next((m['content'] for m in messages if m['role'].lower() == 'system'), "")
        history_msgs = [m for m in messages if m['role'].lower() != 'system']
        tool_instruction = self._prepare_tool_instruction(tools)
        system = ""; user = ""
        if system_content: system += f"{system_content}\n"
        system += f"{tool_instruction}"
        for m in history_msgs:
            role = "USER" if m['role'] == 'user' else "ASSISTANT"
            user += f"=== {role} ===\n"
            for tr in m.get('tool_results', []): user += f'<tool_result>{tr["content"]}</tool_result>\n'
            user += str(m['content']) + "\n"
            self.total_cd_tokens += len(user) // 3
        if self.total_cd_tokens > 9000: self.last_tools = ''
        user += "=== ASSISTANT ===\n" 
        return system + user

    def _parse_mixed_response(self, text):
        remaining_text = text; thinking = ''
        think_match = re.search(r"<think(?:ing)?>(.*?)</think(?:ing)?>", text, re.DOTALL)
        if think_match:
            thinking = think_match.group(1).strip()
            remaining_text = re.sub(r"<think(?:ing)?>(.*?)</think(?:ing)?>", "", remaining_text, flags=re.DOTALL)
        tool_calls, remaining_text = _parse_text_tool_calls(remaining_text)
        if not tool_calls:
            json_strs = []; errors = []
            if '<tool_use>' in remaining_text:
                weaktoolstr = remaining_text.split('<tool_use>')[-1].strip().strip('><')
                json_str = weaktoolstr if weaktoolstr.endswith('}') else ''
                if json_str == '' and '```' in weaktoolstr and weaktoolstr.split('```')[0].strip().endswith('}'):
                    json_str = weaktoolstr.split('```')[0].strip()
                if json_str: json_strs.append(json_str)
                remaining_text = remaining_text.replace('<tool_use>'+weaktoolstr, "")
            elif '"name":' in remaining_text and '"arguments":' in remaining_text:
                json_match = re.search(r'\{.*"name":.*\}', remaining_text, re.DOTALL)
                if json_match:
                    json_strs.append(json_match.group(0).strip())
                    remaining_text = remaining_text.replace(json_match.group(0), "").strip()
            for json_str in json_strs:
                try:
                    data = tryparse(json_str)
                    func_name = data.get('name') or data.get('function') or data.get('tool')
                    args = data.get('arguments') or data.get('args') or data.get('params') or data.get('parameters')
                    if args is None: args = data
                    if func_name: tool_calls.append(MockToolCall(func_name, args))
                except json.JSONDecodeError:
                    errors.append(f'Failed to parse tool_use JSON: {json_str[:200]}')
                    self.last_tools = ''
                except: pass
            if not tool_calls:
                for e in errors:
                    print(f"[Warn] {e}"); tool_calls.append(MockToolCall('bad_json', {'msg': e}))
        return MockResponse(thinking, remaining_text.strip(), tool_calls, text)

def _parse_text_tool_calls(content):
    """Fallback: extract tool calls from text when model doesn't use native tool_use blocks."""
    tcs = []
    # try JSON array: [{"type":"tool_use", "name":..., "input":...}]
    _jp = next((p for p in ['[{"type":"tool_use"', '[{"type": "tool_use"'] if p in content), None)
    if _jp and content.endswith('}]'):
        try:
            idx = content.index(_jp); raw = json.loads(content[idx:])
            tcs = [MockToolCall(b["name"], b.get("input", {}), id=b.get("id", "")) for b in raw if b.get("type") == "tool_use"]
            return tcs, content[:idx].strip()
        except: pass
    # try XML tags: <tool_call>{"name":..., "arguments":...}</tool_call>
    _xp = r"<(?:tool_use|tool_call)>((?:(?!<(?:tool_use|tool_call)>).){15,}?)</(?:tool_use|tool_call)>"
    for s in re.findall(_xp, content, re.DOTALL):
        try:
            d = tryparse(s.strip()); name = d.get('name')
            args = d.get('arguments') or d.get('args') or d.get('input') or {}
            if name: tcs.append(MockToolCall(name, args))
        except: pass
    if tcs: content = re.sub(_xp, "", content, flags=re.DOTALL).strip()
    return tcs, content

def _ensure_text_block(blocks):
    """If response has thinking but no text block, inject a synthetic summary from thinking's first line."""
    if any(b.get("type") == "text" for b in blocks): return None
    th = next((b.get("thinking", "") for b in blocks if b.get("type") == "thinking"), "")
    if not th: return None
    line = th.strip().split('\n', 1)[0]
    txt = "<summary>" + (line[:60] + '...' if len(line) > 60 else line) + "</summary>"
    blocks.insert(1, {"type": "text", "text": txt})
    return txt

def _redact_image_payloads(obj, _depth=0):
    """日志脱敏：去掉 base64 图数据，只保留类型与长度。"""
    if _depth > 12:
        return obj
    if isinstance(obj, dict):
        t = obj.get("type")
        if t == "image":
            src = obj.get("source") if isinstance(obj.get("source"), dict) else {}
            data = src.get("data") if isinstance(src, dict) else None
            n = len(data) if isinstance(data, str) else 0
            return {
                "type": "image",
                "source": {
                    "type": src.get("type", "base64"),
                    "media_type": src.get("media_type", "image/png"),
                    "data": f"<redacted base64 len={n}>",
                },
            }
        if t == "image_url":
            url = ""
            iu = obj.get("image_url")
            if isinstance(iu, dict):
                url = str(iu.get("url") or "")
            elif isinstance(iu, str):
                url = iu
            if url.startswith("data:"):
                head, _, rest = url.partition(",")
                return {
                    "type": "image_url",
                    "image_url": {"url": f"{head},<redacted base64 len={len(rest)}>"},
                }
            return obj
        if t == "input_image":
            url = str(obj.get("image_url") or "")
            if url.startswith("data:"):
                head, _, rest = url.partition(",")
                return {**obj, "image_url": f"{head},<redacted base64 len={len(rest)}>"}
            return obj
        return {k: _redact_image_payloads(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_image_payloads(x, _depth + 1) for x in obj]
    return obj


def _write_llm_log(label, content, log_path=None):
    if not log_path:
        log_path = str(paths.TEMP_DIR / 'model_responses' / f'model_responses_{os.getpid()}.txt')
    os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(content, (dict, list)):
        try:
            content = json.dumps(_redact_image_payloads(content), ensure_ascii=False, indent=2)
        except Exception:
            content = str(content)
    elif isinstance(content, str) and ('"type": "image"' in content or 'data:image/' in content or '"type":"image"' in content):
        try:
            content = json.dumps(_redact_image_payloads(json.loads(content)), ensure_ascii=False, indent=2)
        except Exception:
            # 非完整 JSON 时粗暴截断超长 data URL 片段
            content = re.sub(
                r'(data:image/[^;]+;base64,)[A-Za-z0-9+/=\s]{200,}',
                lambda m: m.group(1) + f"<redacted len≈{len(m.group(0))}>",
                content,
            )
    with open(log_path, 'a', encoding='utf-8', errors='replace') as f:
        f.write(f"=== {label} === {ts}\n{content}\n\n")

def tryparse(json_str):
    try: return json.loads(json_str)
    except: pass
    json_str = json_str.strip().strip('`').replace('json\n', '', 1).strip()
    try: return json.loads(json_str)
    except: pass
    try: return json.loads(json_str[:-1])
    except: pass
    if '}' in json_str: json_str = json_str[:json_str.rfind('}') + 1]
    return json.loads(json_str)

class MixinSession:
    """Multi-session fallback with spring-back to primary."""
    def __init__(self, all_sessions, cfg):
        self._retries, self._base_delay = cfg.get('max_retries', 3), cfg.get('base_delay', 1.5)
        self._spring_sec = cfg.get('spring_back', 300)
        self._sessions = [all_sessions[i].backend if isinstance(i, int) else 
                          next(s.backend for s in all_sessions if type(s) is not dict and s.backend.name == i) for i in cfg.get('llm_nos', [])]
        is_native = lambda s: 'Native' in s.__class__.__name__
        groups = {is_native(s) for s in self._sessions}
        assert len(groups) == 1, f"MixinSession: sessions must be in same group (Native or non-Native), got {[type(s).__name__ for s in self._sessions]}"
        self.name = '|'.join(s.name for s in self._sessions)
        import copy; self._sessions = [copy.copy(s) for s in self._sessions]
        for s in self._sessions:
            if hasattr(s, '_init_cancel_state'): s._init_cancel_state()
        for s in self._sessions: s.max_retries = 0
        self._orig_raw_asks = [s.raw_ask for s in self._sessions]
        self._sessions[0].raw_ask = self._raw_ask
        self.model = getattr(self._sessions[0], 'model', None)
        self._cur_idx, self._switched_at = 0, 0.0
    def __getattr__(self, name): return getattr(self._sessions[0], name)
    _BROADCAST_ATTRS = frozenset({'system', 'tools', 'temperature', 'max_tokens', 'reasoning_effort', 'history', 'on_retry_status', 'on_thinking'})
    def __setattr__(self, name, value):
        if name in self._BROADCAST_ATTRS:
            for s in self._sessions:
                v = openai_tools_to_claude(value) if name == 'tools' and type(s) is NativeClaudeSession else value
                setattr(s, name, v)
        else: object.__setattr__(self, name, value)
    @property
    def primary(self): return self._sessions[0]
    def reset_cancel(self):
        for s in self._sessions:
            if hasattr(s, 'reset_cancel'): s.reset_cancel()
    def is_cancelled(self):
        return any(getattr(s, 'is_cancelled', lambda: False)() for s in self._sessions)
    def cancel_current_request(self):
        for s in self._sessions:
            if hasattr(s, 'cancel_current_request'): s.cancel_current_request()
    def _pick(self):
        if self._cur_idx and time.time() - self._switched_at > self._spring_sec: self._cur_idx = 0
        return self._cur_idx
    def _raw_ask(self, *args, **kwargs):
        base, n = self._pick(), len(self._sessions)
        test_error = lambda x: isinstance(x, str) and x.lstrip().startswith(('!!!Error:', '[Error:'))
        for attempt in range(self._retries + 1):
            idx = (base + attempt) % n
            gen = self._orig_raw_asks[idx](*args, **kwargs)
            print(f'[MixinSession] Using session ({self._sessions[idx].name})')
            last_chunk, return_val, yielded = None, [], False
            try:
                while True:
                    chunk = next(gen); last_chunk = chunk
                    if not yielded and test_error(chunk): continue
                    yield chunk; yielded = True
            except StopIteration as e: return_val = e.value or []
            is_err = test_error(last_chunk)
            if not is_err:
                if attempt > 0: self._cur_idx = idx; self._switched_at = time.time()
                elif isinstance(last_chunk, str) and '[!!! 流异常中断' in last_chunk and n > 1:
                    self._cur_idx = (idx + 1) % n; self._switched_at = time.time()
                    print(f'[MixinSession] Partial failure, next call → s{self._cur_idx} ({self._sessions[self._cur_idx].name})')
                return return_val
            if attempt >= self._retries:
                yield last_chunk; return return_val
            nxt = (base + attempt + 1) % n
            if nxt == base:  # full round failed, delay before next
                rnd = (attempt + 1) // n
                delay = min(30, self._base_delay * (1.5 ** rnd))
                print(f'[MixinSession] {last_chunk[:80]}, round {rnd} exhausted, retry in {delay:.1f}s')
                time.sleep(delay)
            else: print(f'[MixinSession] {last_chunk[:80]}, retry {attempt+1}/{self._retries} (s{idx}→s{nxt})')

THINKING_PROMPT_ZH = """
### 行动规范（持续有效）
每次回复（含工具调用轮）都先在回复文字中包含一个<summary></summary> 中输出极简单行（<30字）物理快照：上次结果新信息+本次意图。此内容进入长期工作记忆。
\n**若用户需求未完成，必须进行工具调用！**
""".strip()
THINKING_PROMPT_EN = """
### Action Protocol (always in effect)
The reply body should first include a minimal one-line (<30 words) physical snapshot in <summary></summary>: new info from last result + current intent. This goes into long-term working memory.
\n**If the user's request is not yet complete, tool calls are required!**
""".strip()

class NativeToolClient:
    @staticmethod
    def _thinking_prompt(): return THINKING_PROMPT_EN if os.environ.get('GA_LANG') == 'en' else THINKING_PROMPT_ZH
    def __init__(self, backend):
        self.backend = backend
        self.backend.system = self._thinking_prompt()
        self.name = self.backend.name
        self._pending_tool_ids = []
        self.last_tools = ''
        self.log_path = None
    def reset_cancel(self):
        if hasattr(self.backend, 'reset_cancel'): self.backend.reset_cancel()
    def cancel_current_request(self):
        if hasattr(self.backend, 'cancel_current_request'): self.backend.cancel_current_request()
    def _uses_native_tools(self):
        return bool(getattr(self.backend, 'native_tools', True))
    def _text_tool_instruction(self, tools):
        return ToolClient(self.backend, auto_save_tokens=False)._prepare_tool_instruction(tools)
    def set_system(self, extra_system, tools=None):
        combined = f"{extra_system}\n\n{self._thinking_prompt()}" if extra_system else self._thinking_prompt()
        if tools and not self._uses_native_tools():
            combined = f"{combined}\n\n{self._text_tool_instruction(tools)}"
        if combined != self.backend.system: print(f"[Debug] Updated system prompt, length {len(combined)} chars.")
        self.backend.system = combined
    def chat(self, messages, tools=None):
        if tools and self._uses_native_tools(): self.backend.tools = tools
        else: self.backend.tools = None
        if not self.backend.history: self._pending_tool_ids = []
        combined_content = []; resp = None; tool_results = []
        for msg in messages:
            c = msg.get('content', '')
            if msg['role'] == 'system': 
                self.set_system(c, tools); continue
            if isinstance(c, str): combined_content.append({"type": "text", "text": c})
            elif isinstance(c, list): combined_content.extend(c)
            if msg['role'] == 'user' and msg.get('tool_results'): tool_results.extend(msg['tool_results'])
        tr_id_set = set();  tool_result_blocks = []
        for tr in tool_results:
            tool_use_id, content = tr.get("tool_use_id", ""), tr.get("content", "")
            tr_id_set.add(tool_use_id)
            if tool_use_id: tool_result_blocks.append({"type": "tool_result", "tool_use_id": tool_use_id, "content": tr.get("content", "")})
            else: combined_content = [{"type": "text", "text": f'<tool_result>{content}</tool_result>'}] + combined_content
        for tid in self._pending_tool_ids:
            if tid not in tr_id_set: tool_result_blocks.append({"type": "tool_result", "tool_use_id": tid, "content": ""})
        self._pending_tool_ids = []
        # Filter whitespace-only text blocks that cause 400 on strict API proxies,
        # but keep native multimodal blocks such as image/image_url.
        filtered_content = [
            c for c in combined_content
            if c.get("type") != "text" or c.get("text", "").strip()
        ]
        final_content = tool_result_blocks + filtered_content
        if not final_content: final_content = [{"type": "text", "text": "."}]
        merged = {"role": "user", "content": final_content}
        _write_llm_log('Prompt', merged, self.log_path)
        gen = self.backend.ask(merged)
        try:
            while True: 
                chunk = next(gen); yield chunk
        except StopIteration as e: resp = e.value
        if resp: _write_llm_log('Response', resp.raw, self.log_path)
        if resp and hasattr(resp, 'tool_calls') and resp.tool_calls: self._pending_tool_ids = [tc.id for tc in resp.tool_calls]
        return resp

def resolve_session(cfg_name):
    cfg = reload_mykeys()[0].get(cfg_name)
    if not cfg: raise ValueError(f"Config '{cfg_name}' not in mykey")
    if 'native' in cfg_name: return (NativeClaudeSession if 'claude' in cfg_name else NativeOAISession)(cfg=cfg)
    if 'claude' in cfg_name: return ClaudeSession(cfg=cfg)
    return LLMSession(cfg=cfg) if 'oai' in cfg_name else None

def resolve_client(cfg_name):
    s = resolve_session(cfg_name)
    return (NativeToolClient(s) if isinstance(s, (NativeClaudeSession, NativeOAISession)) else ToolClient(s)) if s else None

def fast_ask(prompt, cfg_name):
    sess = resolve_session(cfg_name)
    if not sess: raise ValueError(f"fast_ask: '{cfg_name}' unsupported")
    return "".join(sess.raw_ask([{"role": "user", "content": prompt}]))
