"""Helpers that interpret Kubernetes objects read with `oc get -o json`."""

from __future__ import annotations

import json
import sys

TERMINAL_PHASES = {"Succeeded", "Failed"}


def gpu_resource_names(container: dict) -> list:
    """GPU-like extended resources requested or limited by a container.

    Covers full GPUs (nvidia.com/gpu) and MIG slices (nvidia.com/mig-1g.10gb and friends).
    """
    res = container.get("resources") or {}
    names = set()
    for section in ("requests", "limits"):
        for key, qty in (res.get(section) or {}).items():
            if key.startswith("nvidia.com/") and str(qty) not in ("0", ""):
                names.add(key)
    return sorted(names)


def gpu_pods(pod_list: dict) -> list:
    """Pods that are not finished and hold GPU resources, as namespace/name."""
    out = []
    for pod in pod_list.get("items", []):
        phase = (pod.get("status") or {}).get("phase")
        if phase in TERMINAL_PHASES:
            continue
        spec = pod.get("spec") or {}
        containers = (spec.get("containers") or []) + (spec.get("initContainers") or [])
        if any(gpu_resource_names(c) for c in containers):
            meta = pod.get("metadata") or {}
            out.append(f"{meta.get('namespace')}/{meta.get('name')}")
    return sorted(out)


_BIN = {"Ki": 1 << 10, "Mi": 1 << 20, "Gi": 1 << 30, "Ti": 1 << 40, "Pi": 1 << 50, "Ei": 1 << 60}
_DEC = {"k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15, "E": 10**18}


def parse_quantity(q) -> float:
    """A Kubernetes resource quantity ("14584976Ki", "4381Mi", "1.5G", "100m", "1e3") as a number."""
    q = str(q).strip()
    if not q:
        return 0.0
    for suffix, mult in _BIN.items():
        if q.endswith(suffix):
            return float(q[:-2]) * mult
    if q[-1] in _DEC:
        return float(q[:-1]) * _DEC[q[-1]]
    if q.endswith("m"):
        return float(q[:-1]) / 1000
    return float(q)


def pod_request(pod: dict, resource: str) -> float:
    """The scheduler's view of one pod's request: max(sum of containers, largest init container)
    plus pod overhead."""
    spec = pod.get("spec") or {}

    def req(c):
        return parse_quantity(((c.get("resources") or {}).get("requests") or {}).get(resource, 0))
    main = sum(req(c) for c in spec.get("containers") or [])
    init = max((req(c) for c in spec.get("initContainers") or []), default=0)
    return max(main, init) + parse_quantity((spec.get("overhead") or {}).get(resource, 0))


def node_free(node: dict, pod_list: dict, resource: str = "memory") -> int:
    """Allocatable minus what non-terminal pods on the node already request: what a new pod can get."""
    alloc = parse_quantity(((node.get("status") or {}).get("allocatable") or {}).get(resource, 0))
    used = sum(pod_request(p, resource) for p in pod_list.get("items", [])
               if (p.get("status") or {}).get("phase") not in TERMINAL_PHASES)
    return max(0, int(alloc - used))


def _cmd_node_free(args) -> int:
    with open(args.node, encoding="utf-8") as fh:
        node = json.load(fh)
    with open(args.pods, encoding="utf-8") as fh:
        pods = json.load(fh)
    print(node_free(node, pods, args.resource))
    return 0


def _cmd_gpu_pods(_args) -> int:
    for name in gpu_pods(json.load(sys.stdin)):
        print(name)
    return 0


def register(sub) -> None:
    p = sub.add_parser("gpu-pods", help="list non-terminal pods holding GPUs (pod list JSON on stdin)")
    p.set_defaults(func=_cmd_gpu_pods)
    p = sub.add_parser("node-free", help="allocatable minus requests of the pods on a node")
    p.add_argument("--node", required=True, help="oc get node -o json")
    p.add_argument("--pods", required=True, help="oc get pods -A --field-selector spec.nodeName=... -o json")
    p.add_argument("--resource", default="memory")
    p.set_defaults(func=_cmd_node_free)
    register_olm(sub)
    register_cdi(sub)


def _channel_key(name: str):
    """Sort key for channels like v26.7 / v25.10 / stable. Versioned channels sort by number."""
    import re

    m = re.fullmatch(r"v?(\d+)\.(\d+)", name)
    return (1, int(m.group(1)), int(m.group(2))) if m else (0, 0, 0)


def pick_channel(packagemanifest: dict, wanted: str = "") -> dict:
    """Choose an OLM channel: the requested one, else the newest versioned channel, else default.

    The default channel lags: for gpu-operator-certified it still pointed at the deprecated
    v26.3 when v26.7 was current, so trusting it installs an out-of-support operator.
    """
    status = packagemanifest.get("status") or {}
    channels = {c["name"]: c for c in status.get("channels") or []}
    if wanted:
        if wanted not in channels:
            raise ValueError(f"channel {wanted} not in catalog (have: {', '.join(sorted(channels))})")
        name = wanted
    else:
        versioned = sorted((c for c in channels if _channel_key(c)[0]), key=_channel_key)
        name = versioned[-1] if versioned else status.get("defaultChannel")
    return {
        "channel": name,
        "default_channel": status.get("defaultChannel"),
        "current_csv": (channels.get(name) or {}).get("currentCSV", ""),
        "catalog_source": status.get("catalogSource"),
        "catalog_namespace": status.get("catalogSourceNamespace"),
    }


def _cmd_pick_channel(args) -> int:
    try:
        info = pick_channel(json.load(sys.stdin), args.channel or "")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print("\t".join(str(info[k]) for k in ("channel", "catalog_source", "catalog_namespace", "current_csv", "default_channel")))
    return 0


def alm_example(csv: dict, kind: str):
    raw = ((csv.get("metadata") or {}).get("annotations") or {}).get("alm-examples") or "[]"
    for ex in json.loads(raw):
        if ex.get("kind") == kind:
            return ex
    return None


def _cmd_alm_example(args) -> int:
    ex = alm_example(json.load(sys.stdin), args.kind)
    if ex is None:
        return 1
    if args.namespace:
        ex.setdefault("metadata", {})["namespace"] = args.namespace
    print(json.dumps(ex))
    return 0


def register_olm(sub) -> None:
    p = sub.add_parser("olm-channel", help="packagemanifest JSON on stdin -> channel\\tsource\\tns\\tcsv\\tdefault")
    p.add_argument("--channel", default="")
    p.set_defaults(func=_cmd_pick_channel)
    p = sub.add_parser("alm-example", help="CSV JSON on stdin -> the alm-examples entry of KIND")
    p.add_argument("kind")
    p.add_argument("--namespace", default="")
    p.set_defaults(func=_cmd_alm_example)


def parse_cdi_specs(text: str) -> dict:
    """kind -> device names, from the concatenated spec files captured on the node.

    The device plugin writes JSON; nvidia-ctk writes YAML. PyYAML is not available, and only
    `kind` and the device names are needed, so YAML is read with two regular expressions.
    """
    import re

    kinds: dict = {}
    for chunk in re.split(r"^### .*$", text, flags=re.M):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            doc = json.loads(chunk)
            kind = doc.get("kind")
            names = [d.get("name") for d in doc.get("devices") or []]
        except ValueError:
            m = re.search(r"^kind:\s*\"?([^\s\"]+)", chunk, re.M)
            kind = m.group(1) if m else None
            names = re.findall(r"^\s*-\s*name:\s*\"?([^\s\"]+)", chunk, re.M)
        if kind:
            kinds.setdefault(kind, [])
            kinds[kind].extend(n for n in names if n)
    return kinds


def pick_cdi_devices(kinds: dict, uuids: list, all_gpus: bool, indices: list = None) -> list:
    """CDI device names for the requested GPUs: by UUID, "all", or by index.

    The GPU Operator names devices by UUID. `nvidia-ctk cdi generate` on a RHEL server names them by
    index, by UUID, or both, depending on its version and --device-name-strategy; indices are the
    fallback when UUID names are absent.
    """
    for kind in ("k8s.device-plugin.nvidia.com/gpu", "nvidia.com/gpu"):
        names = set(kinds.get(kind, []))
        if uuids and all(u in names for u in uuids):
            return [f"{kind}={u}" for u in uuids]
        if all_gpus and "all" in names:
            return [f"{kind}=all"]
        if indices and all(str(i) in names for i in indices):
            return [f"{kind}={i}" for i in indices]
    if all_gpus and "all" in kinds.get("management.nvidia.com/gpu", []):
        return ["management.nvidia.com/gpu=all"]
    return []


def _cmd_cdi_devices(args) -> int:
    with open(args.specs, encoding="utf-8") as fh:
        kinds = parse_cdi_specs(fh.read())
    uuids = [u for u in args.uuids.split() if u]
    indices = [i for i in args.indices.split() if i]
    for dev in pick_cdi_devices(kinds, uuids, args.all, indices):
        print(dev)
    return 0


def register_cdi(sub) -> None:
    p = sub.add_parser("cdi-devices", help="pick CDI device names for the requested GPUs")
    p.add_argument("--specs", required=True)
    p.add_argument("--uuids", default="")
    p.add_argument("--indices", default="", help="GPU indices, the fallback for index-named CDI devices")
    p.add_argument("--all", action="store_true", help="the run uses every GPU on the node")
    p.set_defaults(func=_cmd_cdi_devices)
