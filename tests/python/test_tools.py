"""Tests for the smaller modules: template, profiles, yamlout, kube, machineset, pricing ledger,
sanitize, offline and report."""

import json
import os
import pathlib
import shutil
import tarfile
import tempfile
import unittest

from benchlib import kube, machineset, offline, pricing, profiles, report, sanitize, template, yamlout
from benchlib.errors import UserError


class Template(unittest.TestCase):
    def test_render_and_missing(self):
        self.assertEqual(template.render("a ${X} b", {"X": "1"}), "a 1 b")
        with self.assertRaises(UserError):
            template.render("${MISSING}", {})

    def test_shell_defaults_pass_through(self):
        self.assertEqual(template.render("r=${replicas:-0} ${X}", {"X": "y"}), "r=${replicas:-0} y")


class Profiles(unittest.TestCase):
    def test_parse_rejects_shell(self):
        self.assertEqual(profiles.parse_text("A=1\n# c\nB='x y'\n"), {"A": "1", "B": "x y"})
        with self.assertRaises(UserError):
            profiles.parse_text("A=$(rm -rf /)\n")

    def test_overrides(self):
        self.assertEqual(profiles.apply_overrides({"A": "1"}, ["A=2", "B=3"]), {"A": "2", "B": "3"})


class Yaml(unittest.TestCase):
    def test_quotes_ambiguous_scalars(self):
        out = yamlout.dump({"a": "yes", "b": "08", "c": "x: y", "d": True, "e": None, "f": [1, "on"]})
        self.assertIn('a: "yes"', out)
        self.assertIn('b: "08"', out)
        self.assertIn('c: "x: y"', out)
        self.assertIn("d: true", out)


class Kube(unittest.TestCase):
    def test_gpu_pods_skip_finished(self):
        def pod(name, phase, res):
            return {"metadata": {"namespace": "n", "name": name}, "status": {"phase": phase},
                    "spec": {"containers": [{"resources": {"limits": res}}]}}
        pl = {"items": [pod("a", "Running", {"nvidia.com/gpu": 1}), pod("b", "Succeeded", {"nvidia.com/gpu": 1}),
                        pod("c", "Running", {"cpu": 1}), pod("d", "Pending", {"nvidia.com/mig-1g.10gb": 1})]}
        names = [p.split("/")[-1].split()[0] for p in kube.gpu_pods(pl)]
        self.assertEqual(names, ["a", "d"])

    def test_pick_channel_prefers_newest_version(self):
        pm = {"status": {"defaultChannel": "v26.3", "catalogSource": "certified-operators",
                         "catalogSourceNamespace": "openshift-marketplace",
                         "channels": [{"name": "v26.3", "currentCSV": "a"}, {"name": "v26.7", "currentCSV": "b"},
                                      {"name": "stable", "currentCSV": "c"}, {"name": "v25.10", "currentCSV": "d"}]}}
        self.assertEqual(kube.pick_channel(pm)["channel"], "v26.7")
        self.assertEqual(kube.pick_channel(pm, "v25.10")["channel"], "v25.10")

    def test_cdi_device_choice(self):
        text = ('### /var/run/cdi/k8s.device-plugin.nvidia.com-gpu.json\n'
                '{"cdiVersion":"0.5.0","kind":"k8s.device-plugin.nvidia.com/gpu","devices":[{"name":"GPU-a"},{"name":"GPU-b"}]}\n'
                '### /var/run/cdi/management.nvidia.com-gpu.yaml\ncdiVersion: 0.5.0\nkind: management.nvidia.com/gpu\n'
                'devices:\n- name: all\n  containerEdits: {}\n')
        kinds = kube.parse_cdi_specs(text)
        self.assertEqual(kube.pick_cdi_devices(kinds, ["GPU-b"], False), ["k8s.device-plugin.nvidia.com/gpu=GPU-b"])
        self.assertEqual(kube.pick_cdi_devices(kinds, ["GPU-x"], True), ["management.nvidia.com/gpu=all"])
        self.assertEqual(kube.pick_cdi_devices(kinds, ["GPU-x"], False), [])


class MachineSet(unittest.TestCase):
    SRC = {"metadata": {"name": "infra-worker-us-east-1a", "namespace": "openshift-machine-api", "uid": "u",
                        "resourceVersion": "1", "labels": {"machine.openshift.io/cluster-api-cluster": "infra"}},
           "spec": {"replicas": 2,
                    "selector": {"matchLabels": {"machine.openshift.io/cluster-api-machineset": "infra-worker-us-east-1a"}},
                    "template": {"metadata": {"labels": {"machine.openshift.io/cluster-api-machineset": "infra-worker-us-east-1a",
                                                         "machine.openshift.io/cluster-api-machine-role": "worker",
                                                         "machine.openshift.io/cluster-api-machine-type": "worker"}},
                                 "spec": {"providerSpec": {"value": {"instanceType": "m6i.large",
                                                                     "blockDevices": [{"ebs": {"volumeSize": 120}}]}}}}},
           "status": {"replicas": 2}}

    def test_clone(self):
        ms = machineset.gpu_machineset(self.SRC, "infra-gpu-us-east-1a", "g6.xlarge", 150, 1, "2026-12-04T12:00:00Z")
        self.assertNotIn("status", ms)
        self.assertNotIn("uid", ms["metadata"])
        self.assertEqual(ms["spec"]["replicas"], 1)
        pv = ms["spec"]["template"]["spec"]["providerSpec"]["value"]
        self.assertEqual(pv["instanceType"], "g6.xlarge")
        self.assertEqual(pv["blockDevices"][0]["ebs"]["volumeSize"], 150)
        self.assertEqual(ms["spec"]["selector"]["matchLabels"][machineset.MS_LABEL], "infra-gpu-us-east-1a")
        self.assertEqual(ms["metadata"]["annotations"][machineset.EXPIRES_ANNOTATION], "2026-12-04T12:00:00Z")
        taints = ms["spec"]["template"]["spec"]["taints"]
        self.assertIn({"key": "nvidia.com/gpu", "value": "true", "effect": "NoSchedule"}, taints)
        self.assertEqual(self.SRC["spec"]["replicas"], 2, "source must not be mutated")

    def test_picks_worker_not_gpu(self):
        gpu = json.loads(json.dumps(self.SRC))
        gpu["metadata"]["name"] = "infra-gpu"
        gpu["metadata"]["labels"][machineset.GPU_LABEL] = "true"
        src = machineset.pick_worker_source({"items": [gpu, self.SRC]})
        self.assertEqual(src["metadata"]["name"], "infra-worker-us-east-1a")


class Ledger(unittest.TestCase):
    def test_step_integration(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ledger.jsonl")
            pricing.ledger_add(p, "create", 1.0, ts=0)
            pricing.ledger_add(p, "gpu-add", 3.0, ts=3600)
            pricing.ledger_add(p, "destroy", 0.0, ts=7200)
            s = pricing.ledger_summary(p, now=10800)
            self.assertAlmostEqual(s["estimated_spend_usd"], 4.0)
            self.assertEqual(s["current_hourly_usd"], 0.0)


class Sanitize(unittest.TestCase):
    def test_installer_password_is_masked(self):
        line = 'INFO Login to the console with user: "kubeadmin", and password: "AbCdE-fGhIj-KlMnO-pQrSt"\n'
        out = sanitize.mask_secrets(line)
        self.assertNotIn("AbCdE", out)
        self.assertIn('user: "kubeadmin"', out)
        self.assertEqual(sanitize.mask_secrets("INFO Install complete!\n"), "INFO Install complete!\n")

    def test_short_node_name_and_setting_names(self):
        san = sanitize.Sanitizer("salt")
        san.learn({"nodes": ["ip-10-0-20-170.ec2.internal"], "cluster": {}})
        out = san.text("run 20261203T175219Z-gpu-burn-job-ip-10-0-20-170 on ip-10-0-20-170.ec2.internal")
        self.assertNotIn("ip-10-0-20-170", out)
        self.assertEqual(san.text("automountServiceAccountToken: false"), "automountServiceAccountToken: false")
        self.assertIn("[REDACTED]", san.text("api_token: abcdef123456"))

    def test_export_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            run = os.path.join(d, "20261204T000000Z-gpu-burn-job-ip-10-0-1-23")
            os.makedirs(os.path.join(run, "raw"))
            with open(os.path.join(run, "run.json"), "w") as fh:
                json.dump({"nodes": ["ip-10-0-1-23.ec2.internal"],
                           "cluster": {"api": "https://api.lab.example.com:6443", "id": "1234abcd-0000-1111-2222-333344445555"}}, fh)
            with open(os.path.join(run, "raw", "stdout.log"), "w") as fh:
                fh.write("node ip-10-0-1-23.ec2.internal at 10.0.1.23 serial <serial>1652322013245</serial>\n"
                         "console https://console-openshift-console.apps.lab.example.com token sha256~abcdefghijklmnopqrstuvwxyz\n")
            with open(os.path.join(run, "raw", "blob.bin"), "wb") as fh:
                fh.write(b"\x00\x01")
            res = sanitize.export([run], d, salt="s")
            self.assertEqual(oct(os.stat(res["mapping"]).st_mode & 0o777), "0o600")
            with tarfile.open(res["archive"]) as tar:
                text = "".join(tar.extractfile(m).read().decode() for m in tar.getmembers() if m.isfile())
                names = " ".join(m.name for m in tar.getmembers())
            for secret in ("10.0.1.23", "lab.example.com", "1652322013245", "sha256~", "1234abcd-0000"):
                self.assertNotIn(secret, text + names, secret)
            self.assertIn("node-1", text)
            self.assertIn("blob.bin", json.dumps(res["dropped_files"]))


class Offline(unittest.TestCase):
    def test_sums_detect_tampering_and_extras(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "a"))
            for f in ("a/x", "y"):
                with open(os.path.join(d, f), "w") as fh:
                    fh.write(f)
            offline.write_sums(d)
            self.assertEqual(offline.verify_sums(d), [])
            with open(os.path.join(d, "y"), "w") as fh:
                fh.write("changed")
            with open(os.path.join(d, "z"), "w") as fh:
                fh.write("new")
            problems = offline.verify_sums(d)
            self.assertIn("checksum mismatch: y", problems)
            self.assertIn("not in SHA256SUMS: z", problems)

    def test_imageset(self):
        cfg = offline.imageset_config("4.18", "v26.7", ["nvcr.io/nvidia/driver:580.95.05-rhcos4.18"], [])
        cats = [c["catalog"] for c in cfg["mirror"]["operators"]]
        self.assertIn("registry.redhat.io/redhat/certified-operator-index:v4.18", cats)
        self.assertEqual(cfg["mirror"]["additionalImages"][0]["name"], "nvcr.io/nvidia/driver:580.95.05-rhcos4.18")


class Report(unittest.TestCase):
    def _run(self, d, rid, mode, value, status="passed", benchmark="gpu-burn", profile="gpu-burn", result_class=None):
        rd = os.path.join(d, rid)
        os.makedirs(os.path.join(rd, "raw"))
        with open(os.path.join(rd, "run.json"), "w") as fh:
            json.dump({"run_id": rid, "benchmark": benchmark, "profile": profile, "mode": mode, "status": status,
                       "result_class": result_class,
                       "nodes": ["n1"], "gpu_count": 1, "gpus": [{"name": "NVIDIA L4"}],
                       "headline": {"name": "Gflop/s", "value": value, "unit": "Gflop/s"}, "cluster": {}}, fh)
        with open(os.path.join(rd, "metrics.json"), "w") as fh:
            json.dump({"telemetry": {"gpus": {}}}, fh)
        return rd

    def test_compare_and_formats(self):
        with tempfile.TemporaryDirectory() as d:
            self._run(d, "r1", "job", 100.0)
            self._run(d, "r2", "podman", 98.0)
            self._run(d, "r3", "host", None, status="failed")
            table = report.rows([report.load_run(x) for x in report.find_runs([d])])
            cmp = {c["mode"]: c for c in report.compare(table)}
            self.assertEqual(cmp["job"]["delta_pct"], 0.0)
            self.assertEqual(cmp["podman"]["delta_pct"], -2.0)
            self.assertIsNone(cmp["host"]["delta_pct"])
            html = report.to_html(table, [report.load_run(x) for x in report.find_runs([d])], "t")
            self.assertTrue(html.startswith("<!DOCTYPE html>"))
            self.assertNotIn("<script", html)
            self.assertIn("failed", report.to_markdown(table, "t"))
            self.assertEqual(report.to_csv(table).count("\n"), 4)

    def test_native_and_emulated_hpl_never_share_a_baseline(self):
        with tempfile.TemporaryDirectory() as d:
            self._run(d, "native", "job", 100.0, benchmark="hpl", profile="hpl", result_class="hpl-fp64-native")
            self._run(d, "emulated", "job", 300.0, benchmark="hpl", profile="hpl",
                      result_class="hpl-fp64-emulated-ozaki2")
            table = report.rows([report.load_run(x) for x in report.find_runs([d])])
            cmp = {c["run_id"]: c for c in report.compare(table)}
            self.assertEqual(cmp["native"]["baseline_run"], "native")
            self.assertEqual(cmp["emulated"]["baseline_run"], "emulated")
            self.assertIn("hpl-fp64-emulated-ozaki2", report.compare_markdown(report.compare(table)))



class Dispatcher(unittest.TestCase):
    def test_every_module_with_commands_is_registered(self):
        import pkgutil
        import benchlib
        from benchlib.__main__ import COMMAND_MODULES
        have = {m.name for m in pkgutil.iter_modules(benchlib.__path__)
                if hasattr(__import__(f"benchlib.{m.name}", fromlist=["register"]), "register")}
        self.assertEqual(have, set(COMMAND_MODULES))

class TemplateCallSites(unittest.TestCase):
    """Every placeholder in a template must be passed by the script that renders it.

    Unit tests of the renderer cannot catch a template/script mismatch; this reads the real call
    sites, so a new placeholder (or a stray one in a comment) fails here instead of at `aws plan`.
    """

    def test_render_template_calls_pass_every_placeholder(self):
        import re
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        calls = 0
        for script in pathlib.Path(root, "scripts").rglob("*.sh"):
            text = script.read_text().replace("\\\n", " ")
            for m in re.finditer(r'render-template "\$BENCH_ROOT/([^"]+)"([^>\n]*)', text):
                calls += 1
                passed = set(re.findall(r"--env (\w+)", m.group(2)))
                placeholders = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)\}", pathlib.Path(root, m.group(1)).read_text()))
                self.assertEqual(placeholders - passed, set(), f"{script.name}: {m.group(1)}")
        self.assertGreaterEqual(calls, 5)


class NodeFree(unittest.TestCase):
    def test_quantities(self):
        from benchlib import kube
        self.assertEqual(kube.parse_quantity("14584976Ki"), 14584976 * 1024)
        self.assertEqual(kube.parse_quantity("4381Mi"), 4381 * (1 << 20))
        self.assertEqual(kube.parse_quantity("1G"), 10**9)
        self.assertEqual(kube.parse_quantity("100m"), 0.1)
        self.assertEqual(kube.parse_quantity("2"), 2)

    def test_free_is_allocatable_minus_live_requests(self):
        from benchlib import kube

        def pod(phase, *reqs, init=None):
            return {"status": {"phase": phase},
                    "spec": {"containers": [{"resources": {"requests": {"memory": r}}} for r in reqs],
                             "initContainers": [{"resources": {"requests": {"memory": init}}}] if init else []}}
        node = {"status": {"allocatable": {"memory": "10Gi"}}}
        pods = {"items": [pod("Running", "1Gi", "512Mi"), pod("Succeeded", "4Gi"), pod("Pending", "100Mi", init="2Gi")]}
        self.assertEqual(kube.node_free(node, pods), (10 << 30) - (1536 << 20) - (2 << 30))


if __name__ == "__main__":
    unittest.main()


class ModeRTools(unittest.TestCase):
    def test_cdi_index_names_from_nvidia_ctk(self):
        # nvidia-ctk cdi generate names devices by index by default.
        kinds = kube.parse_cdi_specs("### /etc/cdi/nvidia.yaml\ncdiVersion: 0.5.0\nkind: nvidia.com/gpu\n"
                                     "devices:\n- name: \"0\"\n- name: \"1\"\n- name: all\n")
        self.assertEqual(kube.pick_cdi_devices(kinds, ["GPU-a", "GPU-b"], True, ["0", "1"]), ["nvidia.com/gpu=all"])
        self.assertEqual(kube.pick_cdi_devices(kinds, ["GPU-b"], False, ["1"]), ["nvidia.com/gpu=1"])
        self.assertEqual(kube.pick_cdi_devices(kinds, ["GPU-b"], False, ["7"]), [])

    def test_fabric_problems(self):
        from benchlib import inventory
        xml = """<nvidia_smi_log><driver_version>580.95</driver_version>
<gpu id="00000000:18:00.0"><product_name>NVIDIA B300</product_name><fabric><state>Completed</state><status>Success</status></fabric></gpu>
<gpu id="00000000:2A:00.0"><product_name>NVIDIA B300</product_name><fabric><state>In Progress</state><status>N/A</status></fabric></gpu>
<gpu id="00000000:3A:00.0"><product_name>NVIDIA B300</product_name><fabric><state>Completed</state><status>Failure</status></fabric></gpu>
<gpu id="00000000:5D:00.0"><product_name>NVIDIA L4</product_name><fabric><state>N/A</state><status>N/A</status></fabric></gpu>
</nvidia_smi_log>"""
        probs = inventory.fabric_problems(inventory.parse_smi_xml(xml))
        self.assertEqual(probs, ["00000000:2A:00.0: NVSwitch fabric state In Progress",
                                 "00000000:3A:00.0: NVSwitch fabric status Failure"])

    def test_run_record_names_the_server(self):
        from benchlib import runrecord
        d = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(d, "raw"))
            pathlib.Path(d, "raw", "exit_code").write_text("0\n")
            pathlib.Path(d, "run-spec.json").write_text(json.dumps({"run_id": "r", "mode": "rhel", "runner": "native"}))
            args = type("A", (), {"image_id": "", "cluster_api": "", "cluster_id": "", "cluster_version": "",
                                  "host_name": "gpu01", "host_os": "Red Hat Enterprise Linux 9.6 (Plow)",
                                  "host_kernel": "5.14.0-570.el9.x86_64", "note": None, "security_deviation": None})()
            rec = runrecord.finalize(d, args)
            self.assertEqual(rec["mode_label"], "R: RHEL server (no OpenShift)")
            self.assertEqual(rec["host"]["hostname"], "gpu01")
            self.assertEqual(rec["runner"], "native")
        finally:
            shutil.rmtree(d)

    def test_inventory_summary_of_a_server_has_no_cluster_section(self):
        from benchlib import inventory
        inv = {"collection": {"target": "rhel", "collected_at": "t", "toolkit_version": "v"}, "cluster": {},
               "gpu_nodes": {"gpu01": {"nvidia_smi": {}, "host": {}, "topology": {}}}}
        text = inventory.summary(inv)
        self.assertIn("Standalone server", text)
        self.assertNotIn("## Cluster", text)
        self.assertIn("## GPU node gpu01", text)

    def test_inventory_of_a_rhel_server_reports_its_daemons_and_no_rhcos_state(self):
        # Sections as node-facts.sh prints them on a RHEL 9 server (captured on the AWS L4 run,
        # 2026-12-05): no rpm-ostree or crio, persistenced running, pgrep -af output for the daemons.
        from benchlib import inventory
        facts = inventory.parse_node_facts(
            "### os-release\nNAME=\"Red Hat Enterprise Linux\"\nVERSION=\"9.9 (Plow)\"\n"
            "### rpm-ostree\nnode-facts.sh: line 10: rpm-ostree: command not found\n"
            "### selinux\nEnforcing\ncontainer_use_devices --> on\n"
            "### crio\nnode-facts.sh: line 10: crio: command not found\n"
            "### fabricmanager\n857 /usr/bin/nvidia-persistenced\n")
        inv = {"collection": {"target": "rhel", "collected_at": "t", "toolkit_version": "v"}, "cluster": {},
               "gpu_nodes": {"gpu01": {"nvidia_smi": {}, "host": facts, "topology": {}}}}
        text = inventory.summary(inv)
        self.assertIn("nvidia-persistenced running, nv-fabricmanager not running", text)
        self.assertNotIn("Layered packages", text)
        self.assertNotIn("CRI-O", text)
        self.assertIn("- SELinux Enforcing, container_use_devices on; podman not installed\n", text)
        self.assertIn("- Host: Red Hat Enterprise Linux 9.9 (Plow), kernel", text)
        self.assertIn("is the NVIDIA driver installed?", text)
