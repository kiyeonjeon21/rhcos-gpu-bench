import json
import unittest

from benchlib import benchmarks as b
from benchlib import manifests as m
from benchlib.errors import UserError
from tests.python.helpers import ROOT, gpus


def _spec(bench="gpu-burn", values=None, nodes=("n1",), count=1):
    s = b.build_spec(bench, "t", values or {"LOAD": "smoke", "DURATION": "30"}, "job", list(nodes), count,
                     gpus(count), ROOT, "20261204T000000Z-test")
    s["image"] = "registry.example/rhcos-gpu-bench/x@sha256:" + "0" * 64
    return s


def pods(objs):
    out = []
    for o in objs:
        if o["kind"] == "Job":
            out.append(o["spec"]["template"]["spec"])
        elif o["kind"] == "Pod":
            out.append(o["spec"])
    return out


class Setup(unittest.TestCase):
    def test_default_has_no_privilege(self):
        objs = m.setup_objects("ns", "cid", [])
        kinds = [o["kind"] for o in objs]
        self.assertNotIn("SecurityContextConstraints", kinds)
        bindings = [o for o in objs if o["kind"] == "RoleBinding"]
        self.assertFalse([x for x in bindings if "scc" in x["roleRef"]["name"]])
        ns = objs[0]
        self.assertEqual(ns["metadata"]["labels"][m.ONBOARD_LABEL], "true")
        self.assertEqual(ns["metadata"]["annotations"][m.CLUSTER_ID_ANNOTATION], "cid")

    def test_features_grant_only_named_service_accounts(self):
        objs = m.setup_objects("ns", "cid", ["host-modes", "rdma"])
        grants = {o["subjects"][0]["name"]: o["roleRef"]["name"] for o in objs
                  if o["kind"] == "RoleBinding" and "scc" in o["roleRef"]["name"]}
        self.assertEqual(grants, {m.SA_NODE_AGENT: "system:openshift:scc:privileged",
                                  m.SA_RDMA: f"system:openshift:scc:{m.RDMA_SCC}"})

    def test_rdma_scc_is_restricted_plus_ipc_lock(self):
        scc = m.rdma_scc()
        self.assertFalse(scc["allowPrivilegedContainer"])
        self.assertFalse(scc["allowHostNetwork"])
        self.assertFalse(scc["allowHostDirVolumePlugin"])
        self.assertIn("IPC_LOCK", scc["allowedCapabilities"])
        self.assertNotIn("hostPath", scc["volumes"])

    def test_unknown_feature(self):
        with self.assertRaises(UserError):
            m.setup_objects("ns", "cid", ["root"])


class Job(unittest.TestCase):
    def test_restricted_v2_compatible(self):
        objs = m.single_node_objects(_spec(), "ns", "#!/bin/sh", "#!/bin/sh")
        (pod,) = pods(objs)
        c = pod["containers"][0]
        self.assertEqual(c["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])
        self.assertTrue(c["securityContext"]["runAsNonRoot"])
        self.assertNotIn("runAsUser", c["securityContext"])
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertFalse([v for v in pod["volumes"] if "hostPath" in v])
        self.assertEqual(c["resources"]["limits"]["nvidia.com/gpu"], 1)

    def test_pinned_to_the_node_through_the_scheduler(self):
        (pod,) = pods(m.single_node_objects(_spec(), "ns", "", ""))
        self.assertNotIn("nodeName", pod)
        term = pod["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0]
        self.assertEqual(term["matchFields"][0]["values"], ["n1"])

    def test_job_cannot_outlive_its_deadline(self):
        job = [o for o in m.single_node_objects(_spec(), "ns", "", "") if o["kind"] == "Job"][0]
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        self.assertGreater(job["spec"]["activeDeadlineSeconds"], 0)
        self.assertIn("ttlSecondsAfterFinished", job["spec"])

    def test_privileged_only_for_privileged_diag(self):
        s = _spec("dcgm", {"DCGM_LEVEL": "1", "DCGM_PRIVILEGED": "1"})
        (pod,) = pods(m.single_node_objects(s, "ns", "", ""))
        self.assertEqual(pod["serviceAccountName"], m.SA_DIAG)
        self.assertTrue(pod["containers"][0]["securityContext"]["privileged"])

    def test_vdbench_pvc_is_labelled_test_volume(self):
        s = _spec("vdbench", {"VDB_WORKLOADS": "seq-read"}, count=0)
        objs = m.single_node_objects(s, "ns", "", "")
        pvc = [o for o in objs if o["kind"] == "PersistentVolumeClaim"][0]
        self.assertEqual(pvc["metadata"]["labels"][m.TEST_VOLUME_LABEL], "true")
        (pod,) = pods(objs)
        self.assertNotIn("limits", pod["containers"][0]["resources"])

    def test_command_file_paths_are_where_the_pod_mounts_them(self):
        # Regression: HPL read /opt/rhcos-gpu-bench/files/HPL.dat while the ConfigMap put it at
        # /opt/rhcos-gpu-bench/run/files/HPL.dat; xhpl then crashed with exit 139 on the first run.
        for bench, values in (("hpl", {"HPL_MEM_FRACTION": "0.1"}),
                              ("vdbench", {"VDB_WORKLOADS": "seq-read"})):
            s = _spec(bench, values, count=0 if bench == "vdbench" else 1)
            objs = m.single_node_objects(s, "ns", "entry", "kx")
            pod = pods(objs)[0]
            vol = next(v for v in pod["volumes"] if v["name"] == "bench")
            mount = next(x for x in pod["containers"][0]["volumeMounts"] if x["name"] == "bench")["mountPath"]
            mounted = {f"{mount}/{i['path']}" for i in vol["configMap"]["items"]}
            for name in s["files"]:
                self.assertIn(f"{b.FILES}/{name}", s["command"])
                self.assertIn(f"{b.FILES}/{name}", mounted, bench)

    def test_configmap_carries_spec_and_files(self):
        s = _spec("hpl", {"HPL_MEM_FRACTION": "0.1"})
        cm = m.single_node_objects(s, "ns", "entry", "kx")[0]
        self.assertIn("file--HPL.dat", cm["data"])
        self.assertEqual(json.loads(cm["data"]["run-spec.json"])["benchmark"], "hpl")


class MultiNode(unittest.TestCase):
    def test_workers_and_launcher(self):
        s = _spec("nccl", {"NCCL_TRANSPORT": "tcp"}, nodes=("a", "b"), count=4)
        objs = m.multi_node_objects(s, "ns", "", "", "quay.io/x/cli@sha256:" + "1" * 64)
        ps = [o for o in objs if o["kind"] == "Pod"]
        roles = sorted(o["metadata"]["labels"]["rhcos-gpu-bench.io/role"] for o in ps)
        self.assertEqual(roles, ["launcher", "worker", "worker"])
        launcher = [o for o in ps if o["metadata"]["labels"]["rhcos-gpu-bench.io/role"] == "launcher"][0]["spec"]
        self.assertEqual(launcher["serviceAccountName"], m.SA_LAUNCHER)
        self.assertNotIn("nvidia.com/gpu", launcher["containers"][0]["resources"].get("limits", {}))
        for w in [o["spec"] for o in ps if o["metadata"]["labels"]["rhcos-gpu-bench.io/role"] == "worker"]:
            self.assertEqual(w["containers"][0]["resources"]["limits"]["nvidia.com/gpu"], 4)
            self.assertNotIn("add", w["containers"][0]["securityContext"]["capabilities"])

    def test_rdma_adds_ipc_lock_and_resource(self):
        s = _spec("nccl", {"NCCL_TRANSPORT": "rdma", "RDMA_RESOURCE": "rdma/rdma_shared_device_a"}, nodes=("a", "b"), count=1)
        objs = m.multi_node_objects(s, "ns", "", "", "cli")
        w = [o for o in objs if o["kind"] == "Pod" and o["metadata"]["labels"]["rhcos-gpu-bench.io/role"] == "worker"][0]["spec"]
        self.assertEqual(w["serviceAccountName"], m.SA_RDMA)
        self.assertEqual(w["containers"][0]["securityContext"]["capabilities"]["add"], ["IPC_LOCK"])
        self.assertEqual(w["containers"][0]["resources"]["limits"]["rdma/rdma_shared_device_a"], 1)


class HostAccess(unittest.TestCase):
    def test_node_agent_uses_dedicated_sa(self):
        p = m.node_agent_pod("ns", "n1", "tools", 600, "agent")
        self.assertEqual(p["spec"]["serviceAccountName"], m.SA_NODE_AGENT)
        self.assertEqual(p["spec"]["activeDeadlineSeconds"], 600)

    def test_prepull_is_unprivileged(self):
        p = m.prepull_pod("ns", "n1", "img", "pp")["spec"]
        self.assertFalse(p["containers"][0]["securityContext"]["allowPrivilegeEscalation"])
        self.assertNotIn("nvidia.com/gpu", str(p["containers"][0]["resources"]))


if __name__ == "__main__":
    unittest.main()
