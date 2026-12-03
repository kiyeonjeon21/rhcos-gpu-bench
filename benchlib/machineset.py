"""GPU MachineSet generation for AWS IPI clusters.

The GPU MachineSet is cloned from a live worker MachineSet so the RHCOS AMI, subnet, security
groups, IAM instance profile and tags are exactly what the installer chose. Hand-written
MachineSets get the AMI wrong first (it is tied to the RHCOS version and region).
"""

from __future__ import annotations

import json
import sys

from .errors import UserError

GPU_LABEL = "rhcos-gpu-bench.io/gpu"
EXPIRES_ANNOTATION = "rhcos-gpu-bench.io/expires-at"
ROLE_LABEL = "machine.openshift.io/cluster-api-machine-role"
MS_LABEL = "machine.openshift.io/cluster-api-machineset"

SERVER_FIELDS = ("uid", "resourceVersion", "creationTimestamp", "generation", "selfLink", "managedFields")


def pick_worker_source(machinesets: dict) -> dict:
    """The first worker MachineSet that is not one of ours.

    Selected by role label, not by name order: '<infra>-gpu-<az>' sorts before
    '<infra>-worker-<az>', so `head -1` would happily clone a GPU MachineSet.
    """
    for ms in sorted(machinesets.get("items", []), key=lambda m: m["metadata"]["name"]):
        labels = ms["metadata"].get("labels") or {}
        tmpl_labels = ((ms["spec"].get("template") or {}).get("metadata") or {}).get("labels") or {}
        if labels.get(GPU_LABEL) == "true":
            continue
        if tmpl_labels.get(ROLE_LABEL) == "worker":
            return ms
    raise UserError("no worker MachineSet to clone (is this an IPI cluster with Machine API?)")


def gpu_machineset(source: dict, name: str, instance_type: str, volume_gb: int, replicas: int,
                   expires_at: str) -> dict:
    ms = json.loads(json.dumps(source))
    ms.pop("status", None)
    meta = ms["metadata"]
    for f in SERVER_FIELDS:
        meta.pop(f, None)
    meta["annotations"] = {EXPIRES_ANNOTATION: expires_at}
    meta["name"] = name
    meta.setdefault("labels", {})[GPU_LABEL] = "true"
    spec = ms["spec"]
    spec["replicas"] = replicas
    # The MachineSet name appears in three places. Miss one and the new set adopts the
    # source's machines, or never sees its own.
    spec["selector"]["matchLabels"][MS_LABEL] = name
    tmpl = spec["template"]
    tmpl["metadata"]["labels"][MS_LABEL] = name
    tmpl["metadata"]["labels"][ROLE_LABEL] = "gpu"
    tmpl["metadata"]["labels"]["machine.openshift.io/cluster-api-machine-type"] = "gpu"
    provider = tmpl["spec"]["providerSpec"]["value"]
    provider["instanceType"] = instance_type
    devices = provider.get("blockDevices") or []
    if not devices or "ebs" not in devices[0]:
        raise UserError("source MachineSet has no EBS root block device to resize")
    devices[0]["ebs"]["volumeSize"] = volume_gb
    node_meta = tmpl["spec"].setdefault("metadata", {})
    node_meta.setdefault("labels", {}).update({"node-role.kubernetes.io/gpu": "", GPU_LABEL: "true"})
    # Keeps ordinary workloads off the expensive node. The GPU Operator's pods tolerate it.
    tmpl["spec"]["taints"] = [{"key": "nvidia.com/gpu", "value": "true", "effect": "NoSchedule"}]
    return ms


def _cmd(args) -> int:
    source = pick_worker_source(json.load(sys.stdin))
    print(json.dumps(gpu_machineset(source, args.name, args.instance_type, args.volume_gb,
                                    args.replicas, args.expires_at), indent=2))
    return 0


def register(sub) -> None:
    p = sub.add_parser("gpu-machineset", help="MachineSet list JSON on stdin -> GPU MachineSet JSON")
    p.add_argument("--name", required=True)
    p.add_argument("--instance-type", required=True)
    p.add_argument("--volume-gb", type=int, required=True)
    p.add_argument("--replicas", type=int, required=True)
    p.add_argument("--expires-at", required=True)
    p.set_defaults(func=_cmd)
