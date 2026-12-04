"""KEY=VALUE profile files.

Profiles are parsed, never sourced, by Python, so a profile cannot run code. The shell side
sources the same files with `set -a`, so the syntax is restricted to what both agree on:
KEY=value, KEY="value with spaces", KEY='value', comments and blank lines.
"""

from __future__ import annotations

import os
import re
import shlex

from .errors import UserError

_LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")


def parse_text(text: str, source: str = "<profile>") -> dict:
    values: dict = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            raise UserError(f"{source}:{lineno}: expected KEY=value, got: {raw!r}")
        key, rest = m.groups()
        if rest and rest[0] not in "\"'" and " #" in rest:
            rest = rest.split(" #", 1)[0].rstrip()
        try:
            parts = shlex.split(rest, comments=False, posix=True) if rest else [""]
        except ValueError as exc:
            raise UserError(f"{source}:{lineno}: {exc}") from exc
        if len(parts) != 1:
            raise UserError(f"{source}:{lineno}: quote values that contain spaces")
        values[key] = parts[0]
    return values


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return parse_text(fh.read(), path)


def resolve(name_or_path: str, kind: str, root: str) -> str:
    """Find profiles/<kind>/<name>.env, or accept an explicit path."""
    if os.sep in name_or_path or name_or_path.endswith(".env"):
        if not os.path.isfile(name_or_path):
            raise UserError(f"profile not found: {name_or_path}")
        return name_or_path
    path = os.path.join(root, "profiles", kind, name_or_path + ".env")
    if not os.path.isfile(path):
        available = sorted(
            f[:-4] for f in os.listdir(os.path.join(root, "profiles", kind))
            if f.endswith(".env") and not f.startswith(".")
        )
        raise UserError(f"unknown {kind} profile '{name_or_path}'. Available: {', '.join(available)}")
    return path


def apply_overrides(values: dict, overrides) -> dict:
    out = dict(values)
    for item in overrides or []:
        if "=" not in item:
            raise UserError(f"--set expects KEY=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        if not _LINE.match(f"{key}=x"):
            raise UserError(f"invalid key in --set: {key!r}")
        out[key] = value
    return out
