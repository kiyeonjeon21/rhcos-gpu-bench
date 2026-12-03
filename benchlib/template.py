"""Strict ${VAR} template rendering.

Only ${NAME} placeholders (upper case) are substituted. A placeholder without a value is an
error, and so is any leftover simple ${name} reference in any case, so a typo such as
${Base_Domain} can never produce a half-rendered install-config.
Shell expansions with operators (${var:-x}, $(cmd), $var) pass through untouched, which lets
templates carry embedded shell scripts. Bare '$' (for example inside a pull secret) is left alone.
"""

from __future__ import annotations

import json
import os
import re
import sys

from .errors import UserError

_PLACEHOLDER = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")
_LEFTOVER = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")


def render(text: str, values: dict) -> str:
    missing = sorted({m for m in _PLACEHOLDER.findall(text) if m not in values})
    if missing:
        raise UserError("template variables without a value: " + ", ".join(missing))
    leftovers = sorted(set(_LEFTOVER.findall(_PLACEHOLDER.sub("", text))))
    if leftovers:
        raise UserError("unsupported placeholder(s) in template (use upper case): " + ", ".join(leftovers))
    return _PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), text)


def _cmd_render(args) -> int:
    values = {}
    for name in args.env or []:
        if name not in os.environ:
            raise UserError(f"environment variable {name} is not set")
        values[name] = os.environ[name]
    for item in args.set or []:
        key, _, value = item.partition("=")
        values[key] = value
    if args.json_values:
        with open(args.json_values, encoding="utf-8") as fh:
            values.update(json.load(fh))
    with open(args.template, encoding="utf-8") as fh:
        text = fh.read()
    sys.stdout.write(render(text, values))
    return 0


def register(sub) -> None:
    p = sub.add_parser("render-template", help="render a ${VAR} template strictly")
    p.add_argument("template")
    p.add_argument("--env", action="append", help="take NAME from the environment (repeatable)")
    p.add_argument("--set", action="append", help="NAME=VALUE (repeatable)")
    p.add_argument("--json-values", help="JSON object with additional values")
    p.set_defaults(func=_cmd_render)
