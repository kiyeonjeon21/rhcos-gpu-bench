"""Kubernetes objects for setup and benchmark runs.

Everything defaults to least privilege: benchmark pods fit the restricted-v2 SCC (non-root,
no added capabilities, RuntimeDefault seccomp). Anything more (privileged DCGM diagnostics,
host-access agents for Modes A/B, IPC_LOCK for RDMA) uses a dedicated service account that only
`./bench setup <feature>` creates, so a run can never escalate silently.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys

from . import yamlout
from .errors import UserError

PART_OF = {"app.kubernetes.io/part-of": "rhcos-gpu-bench"}
ONBOARD_LABEL = "rhcos-gpu-bench.io/enabled"
CLUSTER_ID_ANNOTATION = "rhcos-gpu-bench.io/cluster-id"
RUN_LABEL = "rhcos-gpu-bench.io/run"
TEST_VOLUME_LABEL = "rhcos-gpu-bench.io/test-volume"

SA_RUNNER = "rhcos-gpu-bench-runner"
SA_LAUNCHER = "rhcos-gpu-bench-launcher"
SA_NODE_AGENT = "rhcos-gpu-bench-node-agent"
SA_DIAG = "rhcos-gpu-bench-diag"
SA_RDMA = "rhcos-gpu-bench-rdma"
RDMA_SCC = "rhcos-gpu-bench-rdma"

FEATURES = ("host-modes", "privileged-diag", "rdma")


def short_id(run_id: str) -> str:
    return hashlib.sha256(run_id.encode()).hexdigest()[:8]


def _meta(name: str, ns: str | None = None, labels: dict | None = None, annotations: dict | None = None) -> dict:
    m: dict = {"name": name, "labels": {**PART_OF, **(labels or {})}}
    if ns:
        m["namespace"] = ns
    if annotations:
        m["annotations"] = annotations
    return m


def _sa(name: str, ns: str) -> dict:
    return {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": _meta(name, ns)}


def _scc_binding(sa: str, ns: str, scc: str) -> list:
    """Grant an SCC to one service account through the standard system:openshift:scc:<name> role."""
    return [{
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": _meta(f"{sa}-scc-{scc}", ns),
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                    "name": f"system:openshift:scc:{scc}"},
        "subjects": [{"kind": "ServiceAccount", "name": sa, "namespace": ns}],
    }]


def setup_objects(ns: str, cluster_id: str, features: list) -> list:
    unknown = [f for f in features if f not in FEATURES]
    if unknown:
        raise UserError(f"unknown setup feature(s): {', '.join(unknown)} (known: {', '.join(FEATURES)})")
    annotations = {CLUSTER_ID_ANNOTATION: cluster_id,
                   "rhcos-gpu-bench.io/features": ",".join(sorted(features)) or "none",
                   "openshift.io/description": "rhcos-gpu-bench benchmark workloads"}
    objs = [
        {"apiVersion": "v1", "kind": "Namespace",
         "metadata": _meta(ns, labels={ONBOARD_LABEL: "true",
                                       # Benchmark pods are not production workloads; keep the
                                       # cluster monitoring stack from alerting on their churn.
                                       "openshift.io/cluster-monitoring": "false"},
                           annotations=annotations)},
        _sa(SA_RUNNER, ns),
        _sa(SA_LAUNCHER, ns),
        # Multi-node launcher: may exec into pods of this namespace only, to start MPI daemons.
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role",
         "metadata": _meta("rhcos-gpu-bench-launcher", ns),
         "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch"]},
                   {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["create", "get"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
         "metadata": _meta("rhcos-gpu-bench-launcher", ns),
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "rhcos-gpu-bench-launcher"},
         "subjects": [{"kind": "ServiceAccount", "name": SA_LAUNCHER, "namespace": ns}]},
    ]
    if "host-modes" in features:
        objs += [_sa(SA_NODE_AGENT, ns)] + _scc_binding(SA_NODE_AGENT, ns, "privileged")
    if "privileged-diag" in features:
        objs += [_sa(SA_DIAG, ns)] + _scc_binding(SA_DIAG, ns, "privileged")
    if "rdma" in features:
        objs += [_sa(SA_RDMA, ns), rdma_scc()] + _scc_binding(SA_RDMA, ns, RDMA_SCC)
    return objs


def rdma_scc() -> dict:
    """restricted-v2 plus IPC_LOCK (pinned memory for RDMA). No host network, paths or privilege."""
    return {
        "apiVersion": "security.openshift.io/v1",
        "kind": "SecurityContextConstraints",
        "metadata": _meta(RDMA_SCC, annotations={
            "kubernetes.io/description": "rhcos-gpu-bench: restricted-v2 + IPC_LOCK for GPUDirect RDMA / NCCL IB"}),
        "allowHostDirVolumePlugin": False,
        "allowHostIPC": False,
        "allowHostNetwork": False,
        "allowHostPID": False,
        "allowHostPorts": False,
        "allowPrivilegeEscalation": False,
        "allowPrivilegedContainer": False,
        "allowedCapabilities": ["IPC_LOCK", "NET_BIND_SERVICE"],
        "defaultAddCapabilities": None,
        "fsGroup": {"type": "MustRunAs"},
        "priority": None,
        "readOnlyRootFilesystem": False,
        "requiredDropCapabilities": ["KILL", "MKNOD", "SETUID", "SETGID"],
        "runAsUser": {"type": "MustRunAsRange"},
        "seLinuxContext": {"type": "MustRunAs"},
        "seccompProfiles": ["runtime/default"],
        "supplementalGroups": {"type": "RunAsAny"},
        "users": [],
        "groups": [],
        "volumes": ["configMap", "csi", "downwardAPI", "emptyDir", "ephemeral",
                    "persistentVolumeClaim", "projected", "secret"],
    }


# ---------------------------------------------------------------------------
# Benchmark pods
# ---------------------------------------------------------------------------


def _node_affinity(node: str) -> dict:
    # matchFields on metadata.name is what DaemonSets use: exact node, through the scheduler,
    # so GPU accounting and taints still apply (nodeName would skip both).
    return {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
        "nodeSelectorTerms": [{"matchFields": [{"key": "metadata.name", "operator": "In", "values": [node]}]}]}}}


GPU_TOLERATIONS = [{"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}]
CORDON_TOLERATION = {"key": "node.kubernetes.io/unschedulable", "operator": "Exists", "effect": "NoSchedule"}


def _restricted_container_sc() -> dict:
    return {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
            "runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}


def config_map(spec: dict, ns: str, name: str, entry_sh: str, kubexec_sh: str) -> dict:
    data = {"entry.sh": entry_sh, "kubexec.sh": kubexec_sh}
    for fname, content in (spec.get("files") or {}).items():
        data[f"file--{fname}"] = content
    data["run-spec.json"] = json.dumps(spec, indent=2)
    return {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": _meta(name, ns, {RUN_LABEL: short_id(spec["run_id"])}), "data": data}


def _cm_volume(cm_name: str, spec: dict) -> dict:
    items = [{"key": "entry.sh", "path": "entry.sh", "mode": 0o755},
             {"key": "kubexec.sh", "path": "kubexec.sh", "mode": 0o755},
             {"key": "run-spec.json", "path": "run-spec.json"}]
    items += [{"key": f"file--{f}", "path": f"files/{f}"} for f in (spec.get("files") or {})]
    return {"name": "bench", "configMap": {"name": cm_name, "items": items}}


def _resources(spec: dict, gpus: int, extra: dict | None = None) -> dict:
    limits: dict = {}
    requests: dict = {"cpu": spec.get("cpu") or "1", "memory": spec.get("memory") or "2Gi"}
    if gpus:
        limits["nvidia.com/gpu"] = gpus
    if spec.get("cpu"):
        limits["cpu"] = spec["cpu"]   # requests == limits -> Guaranteed QoS (exclusive cores
    if spec.get("memory"):          # when the kubelet's static CPU manager is enabled)
        limits["memory"] = spec["memory"]
    for k, v in (extra or {}).items():
        limits[k] = v
        requests[k] = v
    out = {"requests": requests}
    if limits:
        out["limits"] = limits
    return out


def _env(spec: dict, wait_collect: int) -> list:
    env = {
        "BENCH_CMD": spec["command"],
        "BENCH_RESULTS": "/results",
        "BENCH_TIMEOUT": str(spec["timeout"]),
        "BENCH_WAIT_COLLECT": str(wait_collect),
        "BENCH_TELEMETRY_INTERVAL": str(spec.get("profile", {}).get("TELEMETRY_INTERVAL", "1")),
        "HOME": "/tmp",
    }
    env.update(spec.get("env") or {})
    return [{"name": k, "value": str(v)} for k, v in env.items()]


def _pod_spec(spec: dict, node: str, cm_name: str, sa: str, command: list, gpus: int,
              wait_collect: int, extra_resources: dict | None = None, caps_add=None) -> dict:
    sec = _restricted_container_sc()
    if spec["security"] == "privileged-diag":
        sec = {"privileged": True, "runAsUser": 0}
    elif caps_add:
        sec["capabilities"]["add"] = caps_add
    volumes = [_cm_volume(cm_name, spec),
               {"name": "results", "emptyDir": {}},
               {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": spec.get("shm", "8Gi")}}]
    mounts = [{"name": "bench", "mountPath": "/opt/rhcos-gpu-bench/run"},
              {"name": "results", "mountPath": "/results"},
              {"name": "dshm", "mountPath": "/dev/shm"}]
    storage = spec.get("storage") or {}
    if storage.get("claim"):
        volumes.append({"name": "data", "persistentVolumeClaim": {"claimName": storage["claim"]}})
        mounts.append({"name": "data", "mountPath": "/data"})
    pod = {
        "serviceAccountName": sa,
        "automountServiceAccountToken": sa == SA_LAUNCHER,
        "restartPolicy": "Never",
        "affinity": _node_affinity(node),
        "tolerations": GPU_TOLERATIONS,
        "enableServiceLinks": False,
        "securityContext": {"runAsNonRoot": spec["security"] != "privileged-diag",
                            "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [{
            "name": "bench",
            "image": spec["image"],
            "imagePullPolicy": "IfNotPresent",
            "command": command,
            "env": _env(spec, wait_collect),
            "resources": _resources(spec, gpus, extra_resources),
            "securityContext": sec,
            "volumeMounts": mounts,
        }],
        "volumes": volumes,
    }
    if spec["security"] == "privileged-diag":
        pod["securityContext"] = {}
    return pod


def single_node_objects(spec: dict, ns: str, entry_sh: str, kubexec_sh: str, wait_collect: int = 900) -> list:
    """ConfigMap + optional PVC + Job for a single-node Mode C run."""
    sid = short_id(spec["run_id"])
    name = f"rgb-{spec['benchmark']}-{sid}"
    labels = {RUN_LABEL: sid, "rhcos-gpu-bench.io/benchmark": spec["benchmark"]}
    objs = [config_map(spec, ns, name, entry_sh, kubexec_sh)]
    storage = spec.get("storage") or {}
    if storage.get("target") == "pvc":
        claim = f"rgb-vdbench-{sid}"
        pvc_spec = {"accessModes": ["ReadWriteOnce"], "volumeMode": "Filesystem",
                    "resources": {"requests": {"storage": storage.get("size", "20Gi")}}}
        if storage.get("storage_class"):
            pvc_spec["storageClassName"] = storage["storage_class"]
        objs.append({"apiVersion": "v1", "kind": "PersistentVolumeClaim",
                     "metadata": _meta(claim, ns, {**labels, TEST_VOLUME_LABEL: "true"}), "spec": pvc_spec})
        storage["claim"] = claim
    elif storage.get("target") == "existing-pvc":
        storage["claim"] = storage["pvc"]
    sa = SA_DIAG if spec["security"] == "privileged-diag" else SA_RUNNER
    pod = _pod_spec(spec, spec["nodes"][0], name, sa, ["/bin/sh", "/opt/rhcos-gpu-bench/run/entry.sh"],
                    spec["gpu_count"], wait_collect)
    objs.append({
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": _meta(name, ns, labels, {"rhcos-gpu-bench.io/run-id": spec["run_id"]}),
        "spec": {
            "backoffLimit": 0,
            # Pull time + run + collection window. The pod can never outlive this.
            "activeDeadlineSeconds": spec["timeout"] + wait_collect + 1800,
            # Safety net if the collector dies: Kubernetes removes the finished Job after a day.
            "ttlSecondsAfterFinished": 86400,
            "template": {"metadata": {"labels": {**PART_OF, **labels}}, "spec": pod},
        },
    })
    return objs


def multi_node_objects(spec: dict, ns: str, entry_sh: str, kubexec_sh: str, cli_image: str,
                       wait_collect: int = 900) -> list:
    """Worker pods (one per node, holding the GPUs) + a launcher pod that runs mpirun.

    The launcher starts MPI daemons in the workers through `oc exec` (kubexec.sh), so no pod
    runs sshd and TCP runs stay within restricted-v2.
    """
    sid = short_id(spec["run_id"])
    base = f"rgb-{spec['benchmark']}-{sid}"
    labels = {RUN_LABEL: sid, "rhcos-gpu-bench.io/benchmark": spec["benchmark"]}
    objs = [config_map(spec, ns, base, entry_sh, kubexec_sh)]
    transport = spec.get("transport") or "tcp"
    extra, caps, annotations = {}, None, {}
    sa = SA_RUNNER
    prof = spec.get("profile") or {}
    if transport == "rdma":
        extra = {prof.get("RDMA_RESOURCE", "rdma/rdma_shared_device_a"): 1}
        caps, sa = ["IPC_LOCK"], SA_RDMA
        if prof.get("RDMA_NETWORKS"):
            annotations["k8s.v1.cni.cncf.io/networks"] = prof["RDMA_NETWORKS"]
    elif transport == "efa":
        extra = {prof.get("EFA_RESOURCE", "vpc.amazonaws.com/efa"): 1, "hugepages-2Mi": "5120Mi"}
        caps, sa = ["IPC_LOCK"], SA_RDMA
    workers = []
    for i, node in enumerate(spec["nodes"]):
        wname = f"{base}-w{i}"
        workers.append(wname)
        pod = _pod_spec(spec, node, base, sa,
                        ["/bin/sh", "-c", "while [ ! -f /tmp/.stop ]; do sleep 5; done"],
                        spec["gpu_count"], 0, extra, caps)
        pod["activeDeadlineSeconds"] = spec["timeout"] + wait_collect + 1800
        pod["hostname"] = wname
        objs.append({"apiVersion": "v1", "kind": "Pod",
                     "metadata": _meta(wname, ns, {**labels, "rhcos-gpu-bench.io/role": "worker"}, annotations or None),
                     "spec": pod})
    hostfile = "\\n".join(f"{w} slots={spec['gpu_count']}" for w in workers)
    wait_workers = " && ".join(f"$BENCH_OC wait --for=condition=Ready pod/{w} --timeout=1200s" for w in workers)
    launcher_spec = dict(spec)
    launcher_spec["command"] = f"printf '{hostfile}\\n' > /tmp/hostfile && {wait_workers} && {spec['command']}"
    pod = _pod_spec(launcher_spec, spec["nodes"][0], base, SA_LAUNCHER,
                    ["/bin/sh", "/opt/rhcos-gpu-bench/run/entry.sh"], 0, wait_collect)
    pod["affinity"] = {}
    pod["activeDeadlineSeconds"] = spec["timeout"] + wait_collect + 1800
    pod["volumes"].append({"name": "tools", "emptyDir": {}})
    pod["containers"][0]["volumeMounts"].append({"name": "tools", "mountPath": "/opt/rhcos-gpu-bench/tools"})
    pod["containers"][0]["env"].append({"name": "BENCH_OC", "value": "/opt/rhcos-gpu-bench/tools/oc"})
    pod["containers"][0]["env"].append({"name": "OMPI_MCA_plm_rsh_agent", "value": "/opt/rhcos-gpu-bench/run/kubexec.sh"})
    pod["initContainers"] = [{
        "name": "oc",
        "image": cli_image,
        "command": ["/bin/sh", "-c", "cp /usr/bin/oc /opt/rhcos-gpu-bench/tools/oc"],
        "securityContext": _restricted_container_sc(),
        "volumeMounts": [{"name": "tools", "mountPath": "/opt/rhcos-gpu-bench/tools"}],
    }]
    objs.append({"apiVersion": "v1", "kind": "Pod",
                 "metadata": _meta(f"{base}-launcher", ns, {**labels, "rhcos-gpu-bench.io/role": "launcher"},
                                   {"rhcos-gpu-bench.io/run-id": spec["run_id"]}),
                 "spec": pod})
    return objs


def node_agent_pod(ns: str, node: str, image: str, lifetime: int, name: str) -> dict:
    """Privileged pod with the host filesystem at /host, for Modes A/B only.

    The same mechanism as `oc debug node/...`, but long-lived for one run and bound to a
    dedicated service account that only `./bench setup host-modes` creates.
    """
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": _meta(name, ns, {"rhcos-gpu-bench.io/role": "node-agent"}),
        "spec": {
            "serviceAccountName": SA_NODE_AGENT,
            "automountServiceAccountToken": False,
            "restartPolicy": "Never",
            "hostPID": True,
            "affinity": _node_affinity(node),
            "tolerations": [{"operator": "Exists"}],
            "activeDeadlineSeconds": lifetime,
            "containers": [{
                "name": "agent",
                "image": image,
                "command": ["/bin/sh", "-c", f"sleep {lifetime}"],
                "securityContext": {"privileged": True, "runAsUser": 0},
                "volumeMounts": [{"name": "host", "mountPath": "/host"}],
                "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}},
            }],
            "volumes": [{"name": "host", "hostPath": {"path": "/", "type": "Directory"}}],
        },
    }


def prepull_pod(ns: str, node: str, image: str, name: str) -> dict:
    """Pull an image onto a node through CRI-O so Podman (same containers-storage) can use it.

    Pulling through the kubelet reuses the cluster's pull secret and mirror configuration
    (IDMS/ITMS), which is what makes Mode B work in a disconnected cluster.
    """
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": _meta(name, ns, {"rhcos-gpu-bench.io/role": "prepull"}),
        "spec": {
            "serviceAccountName": SA_RUNNER,
            "automountServiceAccountToken": False,
            "restartPolicy": "Never",
            "affinity": _node_affinity(node),
            "tolerations": GPU_TOLERATIONS + [CORDON_TOLERATION],
            "activeDeadlineSeconds": 3600,
            "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{"name": "pull", "image": image, "imagePullPolicy": "IfNotPresent",
                            "command": ["/bin/sh", "-c", "true"],
                            "securityContext": _restricted_container_sc(),
                            "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}}}],
        },
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _emit(objs: list, fmt: str) -> None:
    if fmt == "json":
        sys.stdout.write(json.dumps({"apiVersion": "v1", "kind": "List", "items": objs}, indent=2) + "\n")
    else:
        sys.stdout.write(yamlout.dump_all(objs))


def _payload(name: str) -> str:
    root = os.environ.get("BENCH_ROOT", os.getcwd())
    return _read(os.path.join(root, "scripts", "payload", name))


def _cmd_setup(args) -> int:
    _emit(setup_objects(args.namespace, args.cluster_id, [f for f in args.feature or [] if f]), args.format)
    return 0


def _cmd_job(args) -> int:
    with open(args.spec, encoding="utf-8") as fh:
        spec = json.load(fh)
    if not spec.get("image"):
        raise UserError(f"no image for {spec['image_key']}: set it in images.env or the environment")
    if len(spec["nodes"]) > 1:
        if not args.cli_image:
            raise UserError("multi-node runs need --cli-image (the release 'cli' image)")
        objs = multi_node_objects(spec, args.namespace, _payload("entry.sh"), _payload("kubexec.sh"),
                                  args.cli_image, args.wait_collect)
    else:
        objs = single_node_objects(spec, args.namespace, _payload("entry.sh"), _payload("kubexec.sh"),
                                   args.wait_collect)
    _emit(objs, args.format)
    return 0


def _cmd_node_agent(args) -> int:
    _emit([node_agent_pod(args.namespace, args.node, args.image, args.lifetime, args.name)], args.format)
    return 0


def _cmd_prepull(args) -> int:
    _emit([prepull_pod(args.namespace, args.node, args.image, args.name)], args.format)
    return 0


def register(sub) -> None:
    p = sub.add_parser("manifest-setup", help="objects created by ./bench setup")
    p.add_argument("--namespace", required=True)
    p.add_argument("--cluster-id", required=True)
    p.add_argument("--feature", action="append")
    p.add_argument("--format", choices=("yaml", "json"), default="yaml")
    p.set_defaults(func=_cmd_setup)

    p = sub.add_parser("manifest-run", help="Mode C objects for a run spec")
    p.add_argument("--spec", required=True)
    p.add_argument("--namespace", required=True)
    p.add_argument("--cli-image", default="")
    p.add_argument("--wait-collect", type=int, default=900)
    p.add_argument("--format", choices=("yaml", "json"), default="yaml")
    p.set_defaults(func=_cmd_job)

    p = sub.add_parser("manifest-node-agent")
    p.add_argument("--namespace", required=True)
    p.add_argument("--node", required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--lifetime", type=int, default=14400)
    p.add_argument("--name", required=True)
    p.add_argument("--format", choices=("yaml", "json"), default="yaml")
    p.set_defaults(func=_cmd_node_agent)

    p = sub.add_parser("manifest-prepull")
    p.add_argument("--namespace", required=True)
    p.add_argument("--node", required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--format", choices=("yaml", "json"), default="yaml")
    p.set_defaults(func=_cmd_prepull)
