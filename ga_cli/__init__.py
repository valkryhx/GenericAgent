"""
ga_cli - GenericAgent CLI 命令包

作为包导入时，按需惰性重导出 :mod:`genericagent.core.handler` 的稳定核心符号，
避免执行 `ga` / `ga --version` / `ga ink` 时在顶层导入 handler 及重型依赖。
以 ``python -m ga_cli`` 运行时，进入 CLI 命令模式。
"""
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

_EXPORT_NAMES = (
    'GenericAgentHandler', 'smart_format', 'get_global_memory',
    'format_error', 'consume_file', 'code_run', 'script_dir',
    'BaseHandler', 'StepOutcome',
)
__all__ = list(_EXPORT_NAMES)


def __getattr__(name):
    if name in _EXPORT_NAMES:
        from genericagent.core import handler as _handler
        if hasattr(_handler, name):
            val = getattr(_handler, name)
            globals()[name] = val
            return val
    raise AttributeError(f"module 'ga_cli' has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(_EXPORT_NAMES))
