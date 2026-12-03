"""Minimal YAML emitter for manifests and reports.

PyYAML is not available on a stock bastion. Kubernetes accepts JSON too, but the
manifests we write to result directories are read by humans, so we emit block YAML.
Only dicts, lists, str, int, float, bool and None are supported.
"""

from __future__ import annotations

import json
import re

_PLAIN = re.compile(r"^[A-Za-z0-9_./-][A-Za-z0-9_./:@ -]*$")
_RESERVED = {"y", "yes", "n", "no", "true", "false", "on", "off", "null", "~", ""}


def _scalar(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    text = str(value)
    if "\n" in text:
        return json.dumps(text)
    if (
        _PLAIN.match(text)
        and text.lower() not in _RESERVED
        and not text.endswith(" ")
        and not _looks_numeric(text)
        and ": " not in text
        and " #" not in text
    ):
        return text
    return json.dumps(text)


def _looks_numeric(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def _block_literal(text: str, indent: int) -> str:
    pad = " " * indent
    body = "\n".join(pad + line if line else "" for line in text.rstrip("\n").split("\n"))
    return "|\n" + body


def _emit(value, indent: int) -> list[str]:
    pad = " " * indent
    lines: list[str] = []
    if isinstance(value, dict):
        if not value:
            return [pad + "{}"]
        for key, item in value.items():
            k = _scalar(key)
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}{k}:")
                lines.extend(_emit(item, indent + 2))
            elif isinstance(item, str) and "\n" in item:
                lines.append(f"{pad}{k}: {_block_literal(item, indent + 2)}")
            else:
                lines.append(f"{pad}{k}: {_inline(item)}")
        return lines
    if isinstance(value, list):
        if not value:
            return [pad + "[]"]
        for item in value:
            if isinstance(item, (dict, list)) and item:
                sub = _emit(item, indent + 2)
                sub[0] = pad + "- " + sub[0].lstrip()
                lines.extend(sub)
            elif isinstance(item, str) and "\n" in item:
                lines.append(f"{pad}- {_block_literal(item, indent + 2)}")
            else:
                lines.append(f"{pad}- {_inline(item)}")
        return lines
    return [pad + _inline(value)]


def _inline(value) -> str:
    if isinstance(value, dict) and not value:
        return "{}"
    if isinstance(value, list) and not value:
        return "[]"
    return _scalar(value)


def dump(value) -> str:
    return "\n".join(_emit(value, 0)) + "\n"


def dump_all(docs) -> str:
    return "---\n".join(dump(d) for d in docs)
