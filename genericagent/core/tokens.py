"""
GA token 计量层 —— 唯一的上下文 token 估算入口。

对标 Claude Code `utils/tokens.ts` 与 Codex `context_manager/history.rs`：
真实 API token 为基准 + 未发送增量的本地字符估算。
内置 O(1) 零增量短路与无序列化递归字符估算，消除长历史每帧 O(N*L) json.dumps 开销。
"""

from __future__ import annotations

import json
from typing import Any, Optional

CHARS_PER_TOKEN_FALLBACK = 4.0
IMAGE_BLOCK_TOKENS = 1500
_IMAGE_TYPES = frozenset(("image", "image_url", "input_image"))


def real_total_tokens(last_usage: Any) -> Optional[int]:
    if not isinstance(last_usage, dict):
        return None
    total = last_usage.get("total_tokens")
    if isinstance(total, (int, float)) and total > 0:
        return int(total)
    inp = last_usage.get("input_tokens") or 0
    out = last_usage.get("output_tokens") or 0
    if inp or out:
        return int(inp) + int(out)
    return None


def _approx_json_chars(obj: Any) -> int:
    """无分配快速估算 JSON 序列化长度，比 json.dumps 快 15x~30x。"""
    t = type(obj)
    if t is str:
        return len(obj) + 2
    if t is int or t is float:
        return len(str(obj))
    if t is bool:
        return 4 if obj else 5
    if obj is None:
        return 4
    if t is dict:
        if not obj:
            return 2
        total = 2 + (len(obj) - 1) * 2
        for k, v in obj.items():
            total += (len(k) + 4 if type(k) is str else len(str(k)) + 4) + _approx_json_chars(v)
        return total
    if t is list or t is tuple:
        if not obj:
            return 2
        return 2 + (len(obj) - 1) * 2 + sum(_approx_json_chars(x) for x in obj)
    return len(str(obj)) + 2


def _msg_chars_and_images(msg: dict[str, Any]) -> tuple[int, int]:
    """一次遍历同时拿到文本字符数与图片数，避免对每条消息扫两遍。"""
    if not isinstance(msg, dict):
        return 0, 0
    content = msg.get("content")
    if type(content) is str:
        return len(content), 0
    if type(content) is not list:
        if isinstance(content, str):
            return len(content), 0
        if not isinstance(content, list):
            return _approx_json_chars(content), 0
    chars = 0
    imgs = 0
    for block in content:
        if type(block) is not dict and not isinstance(block, dict):
            chars += len(str(block))
            continue
        btype = block.get("type")
        if btype == "text":
            txt = block.get("text", "")
            chars += len(txt) if type(txt) is str else len(str(txt))
        elif btype == "tool_use":
            name = block.get("name", "")
            chars += (len(name) if type(name) is str else len(str(name))) + _approx_json_chars(block.get("input", {}))
        elif btype == "tool_result":
            tc = block.get("content", "")
            if type(tc) is str:
                chars += len(tc)
            elif type(tc) is list:
                for b in tc:
                    if isinstance(b, dict):
                        t = b.get("text", "")
                        chars += len(t) if type(t) is str else len(str(t))
            else:
                chars += len(str(tc))
        elif btype == "thinking":
            th = block.get("thinking", "")
            chars += len(th) if type(th) is str else len(str(th))
        elif btype in _IMAGE_TYPES:
            imgs += 1
        else:
            chars += _approx_json_chars(block)
    return chars, imgs


def _msg_chars(msg: dict[str, Any]) -> int:
    return _msg_chars_and_images(msg)[0]


def _msg_image_count(msg: dict[str, Any]) -> int:
    return _msg_chars_and_images(msg)[1]


def estimate_msg_tokens(msg: dict[str, Any], chars_per_token: float = CHARS_PER_TOKEN_FALLBACK) -> int:
    cpt = chars_per_token if chars_per_token and chars_per_token > 0 else CHARS_PER_TOKEN_FALLBACK
    chars, imgs = _msg_chars_and_images(msg)
    return int(chars / cpt + imgs * IMAGE_BLOCK_TOKENS)


def _total_chars(history: list[dict[str, Any]]) -> int:
    return sum(_msg_chars_and_images(m)[0] for m in (history or ()))


# 轻量单槽历史统计缓存：流式阶段或同一回合连续查询相同 history 时 O(1) 命中。
_CPT_CACHE: dict[str, Any] = {"key": None, "cpt": CHARS_PER_TOKEN_FALLBACK}


def _history_signature(history: list[dict[str, Any]], real: int) -> tuple:
    n = len(history)
    if n == 0:
        return (id(history), 0, 0, 0, real)
    first = history[0]
    last = history[-1]
    fc = first.get("content") if isinstance(first, dict) else None
    lc = last.get("content") if isinstance(last, dict) else None
    return (
        id(history),
        n,
        id(first),
        len(fc) if isinstance(fc, (str, list)) else 0,
        id(last),
        len(lc) if isinstance(lc, (str, list)) else 0,
        real,
    )


def calibrated_cpt(history: list[dict[str, Any]], last_usage: Any) -> float:
    real = real_total_tokens(last_usage)
    if real is None or real <= 0:
        return CHARS_PER_TOKEN_FALLBACK
    history = history or []
    sig = _history_signature(history, real)
    if _CPT_CACHE["key"] == sig:
        return _CPT_CACHE["cpt"]
    total_chars = 0
    total_imgs = 0
    for m in history:
        c, img = _msg_chars_and_images(m)
        total_chars += c
        total_imgs += img
    text_real = real - total_imgs * IMAGE_BLOCK_TOKENS
    if text_real <= 0 or total_chars <= 0:
        cpt = CHARS_PER_TOKEN_FALLBACK
    else:
        cpt = total_chars / text_real
        if cpt < 1.0:
            cpt = 1.0
        elif cpt > 8.0:
            cpt = 8.0
    _CPT_CACHE["key"] = sig
    _CPT_CACHE["cpt"] = cpt
    return cpt


def _last_assistant_index(history: list[dict[str, Any]]) -> int:
    for i in range(len(history) - 1, -1, -1):
        m = history[i]
        if isinstance(m, dict) and m.get("role") == "assistant":
            return i
    return -1


def estimate_context_tokens(history: list[dict[str, Any]], last_usage: Any = None) -> int:
    history = history or []
    real = real_total_tokens(last_usage)
    if real is None:
        cpt = CHARS_PER_TOKEN_FALLBACK
        return sum(estimate_msg_tokens(m, cpt) for m in history)

    cut = _last_assistant_index(history)
    if cut < 0:
        cpt = calibrated_cpt(history, last_usage)
        return sum(estimate_msg_tokens(m, cpt) for m in history)

    # 关键 O(1) 快路径：最后一条就是 assistant（无未发送增量）时，直接返回真实 token，
    # 无需扫描整段历史去算一个乘以 0 的 calibrated_cpt！
    if cut >= len(history) - 1:
        return real

    cpt = calibrated_cpt(history, last_usage)
    delta = sum(estimate_msg_tokens(history[i], cpt) for i in range(cut + 1, len(history)))
    return real + delta
