"""Offline bundle helpers: checksums, manifest, oc-mirror image set, license notice."""

from __future__ import annotations

import hashlib
import json
import os
import sys

from . import yamlout
from .errors import UserError

SUMS = "SHA256SUMS"


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_sums(root: str) -> int:
    entries = []
    for d, _, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            rel = os.path.relpath(p, root)
            if rel == SUMS or os.path.islink(p):
                continue
            entries.append((rel, sha256_file(p)))
    entries.sort()
    with open(os.path.join(root, SUMS), "w", encoding="utf-8") as fh:
        for rel, digest in entries:
            fh.write(f"{digest}  {rel}\n")
    return len(entries)


def verify_sums(root: str) -> list:
    """Returns a list of problems; empty means every file matches and nothing extra exists."""
    path = os.path.join(root, SUMS)
    if not os.path.isfile(path):
        raise UserError(f"{root} has no {SUMS}")
    problems, listed = [], set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                continue
            digest, rel = line.split("  ", 1)
            listed.add(rel)
            p = os.path.join(root, rel)
            if not os.path.isfile(p):
                problems.append(f"missing: {rel}")
            elif sha256_file(p) != digest:
                problems.append(f"checksum mismatch: {rel}")
    for d, _, files in os.walk(root):
        for f in files:
            rel = os.path.relpath(os.path.join(d, f), root)
            if rel != SUMS and rel not in listed:
                problems.append(f"not in {SUMS}: {rel}")
    return problems


def imageset_config(ocp_minor: str, gpu_channel: str, driver_images: list, extra_images: list) -> dict:
    gpu_pkg: dict = {"name": "gpu-operator-certified"}
    if gpu_channel:
        gpu_pkg["channels"] = [{"name": gpu_channel}]
    cfg = {
        "apiVersion": "mirror.openshift.io/v2alpha1",
        "kind": "ImageSetConfiguration",
        "mirror": {
            "operators": [
                {"catalog": f"registry.redhat.io/redhat/redhat-operator-index:v{ocp_minor}",
                 "packages": [{"name": "nfd"}]},
                {"catalog": f"registry.redhat.io/redhat/certified-operator-index:v{ocp_minor}",
                 "packages": [gpu_pkg]},
            ],
        },
    }
    extra = [{"name": i} for i in driver_images + extra_images if i]
    if extra:
        cfg["mirror"]["additionalImages"] = extra
    return cfg


def _cmd_sums(args) -> int:
    if args.verify:
        problems = verify_sums(args.root)
        for p in problems:
            print(p)
        if problems:
            return 1
        print(f"all files match {SUMS}")
        return 0
    n = write_sums(args.root)
    print(f"{n} files listed in {SUMS}")
    return 0


def _cmd_imageset(args) -> int:
    drivers = []
    if args.driver_version:
        drivers.append(f"nvcr.io/nvidia/driver:{args.driver_version}-rhcos{args.ocp_minor}")
    sys.stdout.write(yamlout.dump(imageset_config(args.ocp_minor, args.channel, drivers, args.image or [])))
    return 0


def _cmd_manifest(args) -> int:
    with open(args.images, encoding="utf-8") as fh:
        images = [json.loads(l) for l in fh if l.strip()]
    manifest = {
        "schema": "rhcos-gpu-bench/bundle/v1",
        "toolkit_version": args.version,
        "created_at": args.created_at,
        "ocp_version": args.ocp_version,
        "images": images,
        "operators": {"imageset_config": "operators/imageset-config.yaml",
                      "mirrored": os.path.isdir(os.path.join(args.root, "operators", "mirror"))},
        "excluded": args.excluded or [],
    }
    with open(os.path.join(args.root, "MANIFEST.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    return 0


def register(sub) -> None:
    p = sub.add_parser("bundle-sums", help="write or verify SHA256SUMS for a directory")
    p.add_argument("root")
    p.add_argument("--verify", action="store_true")
    p.set_defaults(func=_cmd_sums)
    p = sub.add_parser("bundle-imageset", help="oc-mirror v2 ImageSetConfiguration for the GPU stack")
    p.add_argument("--ocp-minor", required=True)
    p.add_argument("--channel", default="")
    p.add_argument("--driver-version", default="")
    p.add_argument("--image", action="append")
    p.set_defaults(func=_cmd_imageset)
    p = sub.add_parser("bundle-manifest")
    p.add_argument("root")
    p.add_argument("--images", required=True, help="JSON lines, one per image")
    p.add_argument("--version", required=True)
    p.add_argument("--created-at", required=True)
    p.add_argument("--ocp-version", required=True)
    p.add_argument("--excluded", action="append")
    p.set_defaults(func=_cmd_manifest)
