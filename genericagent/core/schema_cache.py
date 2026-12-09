"""Cache only packaged schema assets. Dynamic tools are resolved on each turn."""

from functools import lru_cache
import json
from pathlib import Path


def _fast_clone_json(obj):
    t = type(obj)
    if t is dict:
        return {k: _fast_clone_json(v) for k, v in obj.items()}
    if t is list:
        return [_fast_clone_json(x) for x in obj]
    return obj


@lru_cache(maxsize=8)
def _read_asset(path, platform, version):
    with open(path, encoding='utf-8') as file:
        text = file.read()
    return json.loads(text if platform == 'nt' else text.replace('powershell', 'bash'))


def load_static_tool_schema(path, platform):
    path = Path(path).resolve()
    stat = path.stat()
    version = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
    return _fast_clone_json(_read_asset(path, platform, version))
