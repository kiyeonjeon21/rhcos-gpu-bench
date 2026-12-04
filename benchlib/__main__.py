"""Dispatcher: python3 -m benchlib <command> [args].

The shell side of the tool calls these for anything that parses or renders data.
Each module exposes register(subparsers).
"""

from __future__ import annotations

import argparse
import importlib
import sys

from .errors import UserError

COMMAND_MODULES = [
    "jsonutil",
    "kube",
    "template",
    "pricing",
    "awsscan",
    "machineset",
    "benchmarks",
    "manifests",
    "parse",
    "runrecord",
    "inventory",
    "report",
    "sanitize",
    "offline",
    "ociextract",
]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="benchlib")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in COMMAND_MODULES:
        importlib.import_module(f"benchlib.{name}").register(sub)
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except BrokenPipeError:
        return 0
    except UserError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
