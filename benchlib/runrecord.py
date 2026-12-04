"""run.json: the record of what actually happened in a run."""

from __future__ import annotations

import json
import os
import subprocess

from . import __version__


def _read(path: str, default: str = "") -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        return default


def toolkit_version(root: str) -> str:
    stamp = _read(os.path.join(root, "VERSION"))
    if stamp:
        return stamp
    try:
        rev = subprocess.run(["git", "-C", root, "describe", "--always", "--dirty"], capture_output=True,
                             text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        rev = ""
    return f"{__version__}+{rev}" if rev else __version__


MODE_LABELS = {"job": "C: OpenShift Job", "podman": "B: Podman on node", "host": "A: host native",
               "rhel": "R: RHEL server (no OpenShift)"}


def _admitted_scc(run_dir: str):
    try:
        with open(os.path.join(run_dir, "pod.json"), encoding="utf-8") as fh:
            return (json.load(fh).get("metadata", {}).get("annotations") or {}).get("openshift.io/scc")
    except (OSError, ValueError):
        return None


def finalize(run_dir: str, args) -> dict:
    spec = json.loads(_read(os.path.join(run_dir, "run-spec.json"), "{}"))
    raw = os.path.join(run_dir, "raw")
    exit_raw = _read(os.path.join(raw, "exit_code"))
    exit_code = int(exit_raw) if exit_raw.lstrip("-").isdigit() else None
    metrics = {}
    if os.path.isfile(os.path.join(run_dir, "metrics.json")):
        metrics = json.loads(_read(os.path.join(run_dir, "metrics.json")))
    if exit_code is None:
        status = "error"
    elif exit_code == 124:
        status = "timeout"
    elif exit_code != 0:
        status = "failed"
    elif metrics and not metrics.get("parse_ok"):
        status = "unparsed"
    elif metrics and not metrics.get("passed"):
        status = "failed"
    else:
        status = "passed"
    image_digest = ""
    if args.image_id and "@sha256:" in args.image_id:
        image_digest = "sha256:" + args.image_id.split("@sha256:", 1)[1]
    elif "@sha256:" in spec.get("image", ""):
        image_digest = "sha256:" + spec["image"].split("@sha256:", 1)[1]
    record = {
        "schema": "rhcos-gpu-bench/run/v1",
        "run_id": spec.get("run_id"),
        "status": status,
        "exit_code": exit_code,
        "benchmark": spec.get("benchmark"),
        "result_class": spec.get("result_class"),
        "profile": spec.get("profile_name"),
        "parameters": spec.get("profile"),
        "mode": spec.get("mode"),
        "mode_label": MODE_LABELS.get(spec.get("mode")),
        "runner": spec.get("runner"),
        "nodes": spec.get("nodes"),
        "gpu_count": spec.get("gpu_count"),
        "gpus": spec.get("gpus"),
        "gpu_profile": (spec.get("gpu_profile") or {}).get("PROFILE"),
        "image": spec.get("image"),
        "image_id": args.image_id or "",
        "image_digest": image_digest,
        "command": spec.get("command"),
        "env": spec.get("env"),
        "timeout_s": spec.get("timeout"),
        "load": spec.get("load"),
        "security": spec.get("security"),
        # What the cluster actually admitted the pod under (Mode C), not only what was requested.
        "admitted_scc": _admitted_scc(run_dir),
        "security_deviations": args.security_deviation or [],
        "storage": spec.get("storage"),
        "started_at": _read(os.path.join(raw, "started_at")) or None,
        "finished_at": _read(os.path.join(raw, "finished_at")) or None,
        "cluster": {"api": args.cluster_api, "id": args.cluster_id, "version": args.cluster_version},
        # Mode R: the standalone server itself (there is no cluster).
        "host": {"hostname": args.host_name, "os": args.host_os, "kernel": args.host_kernel} if args.host_name else None,
        "toolkit_version": toolkit_version(os.environ.get("BENCH_ROOT", os.getcwd())),
        "notes": (spec.get("notes") or []) + (args.note or []),
        "headline": metrics.get("headline"),
    }
    with open(os.path.join(run_dir, "run.json"), "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2)
    return record


def _cmd(args) -> int:
    rec = finalize(args.run_dir, args)
    print(rec["status"])
    return 0


def register(sub) -> None:
    p = sub.add_parser("run-finalize", help="write run.json for a result directory")
    p.add_argument("run_dir")
    p.add_argument("--image-id", default="")
    p.add_argument("--cluster-api", default="")
    p.add_argument("--cluster-id", default="")
    p.add_argument("--cluster-version", default="")
    p.add_argument("--host-name", default="")
    p.add_argument("--host-os", default="")
    p.add_argument("--host-kernel", default="")
    p.add_argument("--note", action="append")
    p.add_argument("--security-deviation", action="append")
    p.set_defaults(func=_cmd)
