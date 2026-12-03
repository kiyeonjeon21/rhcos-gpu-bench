"""Tiny jq replacement for the few lookups the shell side needs."""

from __future__ import annotations

import json
import sys
from typing import Any


def get_path(data: Any, path: str, default: Any = None) -> Any:
    """Look up a dotted path. Integer segments index lists. Missing -> default."""
    cur = data
    if not path:
        return cur
    for part in path.split("."):
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return default
        elif isinstance(cur, dict):
            if part not in cur:
                return default
            cur = cur[part]
        else:
            return default
    return cur


def load(path: str) -> Any:
    if path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _cmd_get(args) -> int:
    value = get_path(load(args.file), args.path)
    if value is None:
        return 1
    if isinstance(value, (dict, list)):
        print(json.dumps(value))
    elif isinstance(value, bool):
        print("true" if value else "false")
    else:
        print(value)
    return 0


def register(sub) -> None:
    p = sub.add_parser("json-get", help="print a value at a dotted path (exit 1 if missing)")
    p.add_argument("file", help="JSON file, or - for stdin")
    p.add_argument("path")
    p.set_defaults(func=_cmd_get)
