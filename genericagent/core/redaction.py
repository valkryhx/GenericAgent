from __future__ import annotations

import copy
from functools import lru_cache
import re
from typing import Any

REDACTION = "[REDACTED]"

SENSITIVE_KEY_RE = re.compile(
    r"(?i)(^|[_\-\s])(?:password|passwd|pwd|secret|token|access[_\-]?token|refresh[_\-]?token|api[_\-]?key|apikey|x[_\-]?api[_\-]?key|authorization|cookie|set[_\-]?cookie|private[_\-]?key|credential|client[_\-]?secret|tavilyapikey)(?:$|[_\-\s])"
)

# 廉价单次关键词预筛：TEXT_PATTERNS 的 9 条正则全部依赖下列关键词之一，
# 99%+ 正常代码/对话/日志未命中任一关键词时可 100% 等价跳过 9 条回溯正则。
_FAST_CANDIDATE_RE = re.compile(
    r"(?i)(?:bearer\s|api[_-]?key|apikey|token|secret|password|cookie|jwt|sk-|private key|authorization)"
)

_IMMUTABLE_SCALARS = (int, float, bool, bytes, type(None))

TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)\b(Authorization\s*[:=]\s*Bearer\s+)([^\[\]\s,;}\)]+)"),
        rf"\1{REDACTION}",
    ),
    (
        re.compile(r"(?i)\b(Bearer\s+)([^\[\]\s,;}\)]+)"),
        rf"\1{REDACTION}",
    ),
    (
        re.compile(r"(?i)\b(x-api-key\s*[:=]\s*['\"]?)([^\[\]'\"\s,;}\)]+)"),
        rf"\1{REDACTION}",
    ),
    (
        re.compile(r"(?i)\b((?:set-cookie|cookie)\s*[:=]\s*)([^\[\]\s;,}]+)"),
        rf"\1{REDACTION}",
    ),
    (
        re.compile(r"(?i)([?&][^=\s&]*(?:api[_-]?key|token|secret|password|apikey|tavilyapikey)[^=\s&]*=)([^&\s]+)"),
        rf"\1{REDACTION}",
    ),
    (
        re.compile(r"(?i)(['\"]?(?:api[_-]?key|apikey|password|client[_-]?secret|access[_-]?token|refresh[_-]?token|(?<!forbidden\s)token|secret)['\"]?\s*[:=]\s*['\"]?)([^'\"\s,;}\]\)]+)"),
        rf"\1{REDACTION}",
    ),
    (
        re.compile(r"(?i)\b(jwt\s*[:=]\s*['\"]?)([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"),
        rf"\1{REDACTION}",
    ),
    (
        re.compile(r"\b(sk-ant-[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]+)"),
        REDACTION,
    ),
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
        REDACTION,
    ),
)


def redact_sensitive_text(text: str) -> str:
    redacted = text if type(text) is str else str(text)
    if not redacted or _FAST_CANDIDATE_RE.search(redacted) is None:
        return redacted
    for pattern, replacement in TEXT_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


@lru_cache(maxsize=1024)
def _is_sensitive_key_str(normalized: str) -> bool:
    return bool(SENSITIVE_KEY_RE.search(normalized))


def is_sensitive_key(key: Any) -> bool:
    if key is None:
        return False
    normalized = key if type(key) is str else str(key)
    if not normalized:
        return False
    return _is_sensitive_key_str(normalized)


def sanitize(value: Any) -> Any:
    t = type(value)
    if t is str:
        return redact_sensitive_text(value)
    if t in _IMMUTABLE_SCALARS:
        return value
    if t is dict:
        return {
            (key if type(key) in (str, int, float, bool, type(None)) else copy.deepcopy(key)): (
                REDACTION if is_sensitive_key(key) else sanitize(item)
            )
            for key, item in value.items()
        }
    if t is list:
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {
            (key if type(key) in (str, int, float, bool, type(None)) else copy.deepcopy(key)): (
                REDACTION if is_sensitive_key(key) else sanitize(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize(item) for item in value)
    if isinstance(value, set):
        return {sanitize(item) for item in value}
    return copy.deepcopy(value)
