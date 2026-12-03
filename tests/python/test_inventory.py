import os
import tempfile
import unittest
import json

from benchlib import inventory

TOPO = ("\tGPU0\tGPU1\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\n"
        "GPU0\t X \tNV18\t0-55\t0\t\tN/A\n"
        "GPU1\tNV18\t X \t0-55\t0\t\tN/A\n\n"
        "Legend:\n\n  X    = Self\n  NV#  = Connection traversing a bonded set of # NVLinks\n")

SMI = """<?xml version="1.0" ?>
<nvidia_smi_log><driver_version>580.95.05</driver_version><cuda_version>13.0</cuda_version>
<attached_gpus>1</attached_gpus>
<gpu id="00000000:38:00.0"><product_name>NVIDIA L4</product_name><product_architecture>Ada Lovelace</product_architecture>
<uuid>GPU-1</uuid><serial>1234</serial><fb_memory_usage><total>23034 MiB</total></fb_memory_usage>
<mig_mode><current_mig>N/A</current_mig></mig_mode>
<pci><pci_gpu_link_info><pcie_gen><max_link_gen>4</max_link_gen><current_link_gen>4</current_link_gen></pcie_gen>
<link_widths><max_link_width>16x</max_link_width><current_link_width>16x</current_link_width></link_widths></pci_gpu_link_info></pci>
</gpu></nvidia_smi_log>"""

FACTS = """### os-release
NAME="Red Hat Enterprise Linux CoreOS"
VERSION="418.94.202511041234-0"
RHEL_VERSION=9.4
### rpm-ostree
{"deployments":[{"version":"418.94.202511041234-0","checksum":"abc","requested-packages":[]}]}
### uname
Linux ip-10-0-1-23 5.14.0-427.97.1.el9_4.x86_64 #1 SMP x86_64 GNU/Linux
### selinux
Enforcing
container_use_devices --> off
### gpu-numa
0000:38:00.0 numa=0 link=16.0_GT/sx16 max=16.0_GT/sx16
### cdi-kinds
"kind": "k8s.device-plugin.nvidia.com/gpu"
kind: management.nvidia.com/gpu
### nvidia-module
NVRM version: NVIDIA UNIX Open Kernel Module for x86_64  580.95.05  Release Build
"""


class Inventory(unittest.TestCase):
    def test_topo(self):
        t = inventory.parse_topo(TOPO)
        self.assertEqual(t["matrix"]["GPU0"]["GPU1"], "NV18")
        self.assertTrue(t["nvlink"])
        self.assertEqual(t["affinity"]["GPU1"], {"cpu_affinity": "0-55", "numa_affinity": "0"})

    def test_smi(self):
        s = inventory.parse_smi_xml(SMI)
        g = s["gpus"][0]
        self.assertEqual((g["name"], g["memory_total"], g["pcie_width_max"]), ("NVIDIA L4", "23034 MiB", "16"))
        self.assertIsNone(g["mig_mode"])

    def test_node_facts(self):
        f = inventory.parse_node_facts(FACTS)
        self.assertEqual(f["os"]["rhel_version"], "9.4")
        self.assertEqual(f["kernel"], "5.14.0-427.97.1.el9_4.x86_64")
        self.assertEqual(f["selinux"], {"mode": "Enforcing", "container_use_devices": "off"})
        self.assertTrue(f["open_kernel_module"])
        self.assertEqual(f["cdi_kinds"], ["k8s.device-plugin.nvidia.com/gpu", "management.nvidia.com/gpu"])
        self.assertEqual(f["os"]["deployment"]["layered_packages"], [])

    def test_build_joins_numa_and_tolerates_missing(self):
        with tempfile.TemporaryDirectory() as d:
            nd = os.path.join(d, "raw", "nodes", "n1")
            os.makedirs(nd)
            os.makedirs(os.path.join(d, "raw", "cluster"))
            with open(os.path.join(nd, "nvidia-smi-q.xml"), "w") as fh:
                fh.write(SMI)
            with open(os.path.join(nd, "node-facts.txt"), "w") as fh:
                fh.write(FACTS)
            inv = inventory.build(d)
            self.assertEqual(inv["gpu_nodes"]["n1"]["nvidia_smi"]["gpus"][0]["numa_node"], "0")
            text = inventory.summary(inv)
            self.assertIn("NVIDIA L4", text)
            self.assertIn("ClusterPolicy: not found", text)
            json.dumps(inv)



class SectionSplitting(unittest.TestCase):
    def test_header_glued_to_output_without_final_newline(self):
        # rpm-ostree status --json ends without a newline; captured on RHCOS 9.6 (OCP 4.20).
        text = '### rpm-ostree\n{\n  "deployments": []\n}### uname\nLinux n1 5.14.0-570.154.1.el9_6.x86_64 #1 SMP x86_64 GNU/Linux\n'
        s = inventory.split_sections(text)
        self.assertEqual(s["rpm-ostree"], '{\n  "deployments": []\n}')
        self.assertEqual(inventory.parse_node_facts(text)["kernel"], "5.14.0-570.154.1.el9_6.x86_64")


if __name__ == "__main__":
    unittest.main()
