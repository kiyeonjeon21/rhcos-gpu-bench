"""Inventory: raw collector output -> inventory.json + summary.md.

The collector (scripts/cmd/inventory.sh) only writes raw files:

  raw/cluster/{clusterversion,nodes,csvs,clusterpolicy,storageclasses,machineconfigpools}.json
  raw/nodes/<node>/{nvidia-smi-q.xml,topo.txt,nvlink.txt,node-facts.txt}

Everything is derived here, so a collection from an air-gapped site can be re-parsed later.
Missing files mean "not collected", never "not present": the summary says which.
"""

from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET

from .errors import UserError


def _load_json(path: str):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, ValueError):
        return None


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def _t(node, path):
    el = node.find(path) if node is not None else None
    return el.text.strip() if el is not None and el.text and el.text.strip() not in ("N/A", "") else None


# ---------------------------------------------------------------------------
# nvidia-smi -q -x
# ---------------------------------------------------------------------------


def parse_smi_xml(text: str) -> dict:
    if not text.strip():
        return {}
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return {"error": "unparseable nvidia-smi XML"}
    gpus = []
    for g in root.findall("gpu"):
        gpus.append({
            "pci_bus_id": g.get("id"),
            "name": _t(g, "product_name"),
            "architecture": _t(g, "product_architecture"),
            "uuid": _t(g, "uuid"),
            "serial": _t(g, "serial"),
            "vbios": _t(g, "vbios_version"),
            "board_part_number": _t(g, "board_part_number"),
            "memory_total": _t(g, "fb_memory_usage/total"),
            "mig_mode": _t(g, "mig_mode/current_mig"),
            "ecc_mode": _t(g, "ecc_mode/current_ecc"),
            "persistence_mode": _t(g, "persistence_mode"),
            "compute_mode": _t(g, "compute_mode"),
            "addressing_mode": _t(g, "addressing_mode"),
            "pcie_gen_current": _t(g, "pci/pci_gpu_link_info/pcie_gen/current_link_gen"),
            "pcie_gen_max": _t(g, "pci/pci_gpu_link_info/pcie_gen/max_link_gen"),
            "pcie_width_current": (_t(g, "pci/pci_gpu_link_info/link_widths/current_link_width") or "").rstrip("x") or None,
            "pcie_width_max": (_t(g, "pci/pci_gpu_link_info/link_widths/max_link_width") or "").rstrip("x") or None,
            "power_limit": _t(g, "gpu_power_readings/current_power_limit") or _t(g, "power_readings/power_limit"),
            "power_limit_default": _t(g, "gpu_power_readings/default_power_limit") or _t(g, "power_readings/default_power_limit"),
            "clocks_max_sm": _t(g, "max_clocks/sm_clock"),
            "clocks_max_mem": _t(g, "max_clocks/mem_clock"),
            "applications_clocks_sm": _t(g, "applications_clocks/graphics_clock"),
            "temperature": _t(g, "temperature/gpu_temp"),
            "retired_pages_pending": _t(g, "retired_pages/pending_retirement"),
            "remapped_rows_pending": _t(g, "remapped_rows/remapped_row_pending"),
            "remapped_rows_failure": _t(g, "remapped_rows/remapped_row_failure_occurred"),
            "ecc_uncorrected_aggregate": _t(g, "ecc_errors/aggregate/dram_uncorrectable")
            or _t(g, "ecc_errors/aggregate/double_bit/total"),
            "fabric_state": _t(g, "fabric/state"),
            "fabric_status": _t(g, "fabric/status"),
            "numa_node": None,
        })
    return {
        "driver_version": _t(root, "driver_version"),
        "cuda_version": _t(root, "cuda_version"),
        "attached_gpus": _t(root, "attached_gpus"),
        "gpus": gpus,
    }


def fabric_problems(smi: dict) -> list:
    """GPUs on an NVSwitch system whose fabric is not up. CUDA cannot use them until it is.

    nvidia-smi reports the fabric per GPU on NVSwitch systems: state "Not Started" -> "In Progress" ->
    "Completed", and a healthy GPU ends at "Completed" with status "Success" (NVIDIA MNNVL user guide).
    "Completed" with another status (e.g. "Unknown Error") is a failed registration. Other GPUs report
    N/A or "Not Supported"; both are fine. The XML element names (fabric/state, fabric/status) have not
    been seen on a real NVSwitch system yet: if they differ, this finds nothing rather than failing.
    """
    out = []
    for g in smi.get("gpus") or []:
        state, status = g.get("fabric_state"), g.get("fabric_status")
        if state in (None, "Not Supported"):
            continue
        if state != "Completed":
            out.append(f"{g.get('pci_bus_id')}: NVSwitch fabric state {state}")
        elif status not in (None, "Success"):
            out.append(f"{g.get('pci_bus_id')}: NVSwitch fabric status {status}")
    return out


def parse_topo(text: str) -> dict:
    """nvidia-smi topo -m: tab-separated GPU/NIC link matrix plus CPU/NUMA affinity per GPU."""
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        return {}
    header = [h.strip() for h in re.split(r"\t+", lines[0].strip())]
    matrix, affinity = {}, {}
    for line in lines[1:]:
        cells = [c.strip() for c in line.split("\t")]
        name = cells[0]
        if not re.match(r"^(GPU|NIC)\d+$", name):
            continue
        values = [c for c in cells[1:]]
        # Empty cells come from doubled tabs before "GPU NUMA ID"; drop them to realign.
        values = [v for i, v in enumerate(values) if v or i == 0]
        row = dict(zip(header, values))
        matrix[name] = {k: v for k, v in row.items() if re.match(r"^(GPU|NIC)\d+$", k)}
        if name.startswith("GPU"):
            affinity[name] = {"cpu_affinity": row.get("CPU Affinity"), "numa_affinity": row.get("NUMA Affinity")}
    gpu_links = {cell for row, cols in matrix.items() if row.startswith("GPU")
                 for col, cell in cols.items() if col.startswith("GPU") and cell != "X"}
    return {"matrix": matrix, "affinity": affinity, "gpu_link_types": sorted(gpu_links),
            "nvlink": any(c.startswith("NV") for c in gpu_links)}


def parse_nvlink(text: str) -> dict:
    links: dict = {}
    current = None
    for line in text.splitlines():
        m = re.match(r"^GPU (\d+):", line)
        if m:
            current = m.group(1)
            links[current] = []
            continue
        m = re.match(r"^\s+Link (\d+):\s*(.*)$", line)
        if m and current is not None:
            links[current].append({"link": int(m.group(1)), "state": m.group(2).strip()})
    active = {g: sum(1 for l in v if "inactive" not in l["state"].lower()) for g, v in links.items()}
    return {"links_per_gpu": active, "raw_lines": len(text.splitlines())} if links else {}


# ---------------------------------------------------------------------------
# node-facts.sh
# ---------------------------------------------------------------------------


def split_sections(text: str) -> dict:
    out: dict = {}
    cur = None
    # A command whose output lacks a final newline (rpm-ostree --json) glues the next header onto
    # its last line; split such headers back onto their own line.
    text = re.sub(r"(?<=[^\n])### ([a-z0-9-]+)$", r"\n### \1", text, flags=re.M)
    for line in text.splitlines():
        m = re.match(r"^### (\S+)$", line)
        if m:
            cur = m.group(1)
            out[cur] = []
        elif cur:
            out[cur].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def _json_or_none(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def parse_node_facts(text: str) -> dict:
    s = split_sections(text)
    if not s:
        return {}
    facts: dict = {}
    osr = dict(re.findall(r'^(\w+)="?(.*?)"?$', s.get("os-release", ""), re.M))
    facts["os"] = {"name": osr.get("NAME"), "version": osr.get("VERSION"), "rhel_version": osr.get("RHEL_VERSION") or osr.get("REDHAT_SUPPORT_PRODUCT_VERSION"),
                   "openshift_version": osr.get("OPENSHIFT_VERSION"), "ostree_version": osr.get("OSTREE_VERSION")}
    ro = _json_or_none(s.get("rpm-ostree", ""))
    if ro and ro.get("deployments"):
        d = ro["deployments"][0]
        facts["os"]["deployment"] = {"version": d.get("version"), "checksum": d.get("checksum"),
                                     "layered_packages": d.get("requested-packages") or [],
                                     "local_overrides": bool(d.get("requested-base-removals") or d.get("requested-base-local-replacements")
                                                            or d.get("base-local-replacements"))}
    facts["kernel"] = s.get("uname", "").split()[2] if len(s.get("uname", "").split()) > 2 else None
    facts["kernel_cmdline"] = s.get("cmdline")
    cpu = _json_or_none(s.get("lscpu", ""))
    if cpu:
        kv = {e["field"].rstrip(":"): e.get("data") for e in cpu.get("lscpu", []) if isinstance(e, dict)}
        facts["cpu"] = {k: kv.get(k) for k in ("Model name", "Architecture", "CPU(s)", "Socket(s)",
                                               "Core(s) per socket", "Thread(s) per core", "NUMA node(s)")}
    mem = dict(re.findall(r"^(\w+):\s+(\d+)", s.get("meminfo", ""), re.M))
    facts["memory_kb"] = int(mem["MemTotal"]) if "MemTotal" in mem else None
    facts["hugepages"] = {k: mem.get(k) for k in ("HugePages_Total", "HugePages_Free", "Hugepagesize")}
    facts["numa_nodes"] = [l for l in s.get("numa", "").splitlines() if l]
    facts["pci_gpus"] = [l for l in s.get("pci-nvidia", "").splitlines() if l]
    facts["gpu_pcie"] = []
    for l in s.get("gpu-numa", "").splitlines():
        toks = l.split()
        if toks:
            kv = dict(t.split("=", 1) for t in toks[1:] if "=" in t)
            facts["gpu_pcie"].append({"bdf": toks[0], **kv})
    facts["pci_mellanox"] = [l for l in s.get("pci-network", "").splitlines() if l]
    facts["pci_efa"] = [l for l in s.get("pci-efa", "").splitlines() if l]
    facts["infiniband_ports"] = [l for l in s.get("ib", "").splitlines() if l]
    facts["netdev"] = [l for l in s.get("netdev", "").splitlines() if l]
    blk = _json_or_none(s.get("lsblk", ""))
    facts["block_devices"] = (blk or {}).get("blockdevices", [])
    sel = s.get("selinux", "").splitlines()
    facts["selinux"] = {"mode": sel[0] if sel else None,
                        "container_use_devices": sel[1].split("-->")[-1].strip() if len(sel) > 1 and "-->" in sel[1] else None}
    pod = _json_or_none(s.get("podman", ""))
    facts["podman_version"] = ((pod or {}).get("Client") or {}).get("Version") if pod else (s.get("podman") or None)
    facts["crio_version"] = (re.search(r"crio version ([\w.\-]+)", s.get("crio", "")) or [None, None])[1]
    facts["cdi_specs"] = [l.split()[0] for l in s.get("cdi", "").splitlines() if l]
    facts["cdi_kinds"] = sorted(set(re.findall(r'(?:"kind": *"|^kind:\s*"?)([^"\s]+)', s.get("cdi-kinds", ""), re.M)))
    facts["driver_root_libcuda"] = [l for l in s.get("driver-root", "").splitlines() if "libcuda" in l]
    facts["driver_root_smi"] = any("nvidia-smi" in l for l in s.get("driver-root", "").splitlines())
    facts["dev_nvidia"] = [l.split()[-1] for l in s.get("dev-nvidia", "").splitlines() if "/dev/" in l]
    facts["kernel_modules"] = [l.split()[0] for l in s.get("modules", "").splitlines() if l]
    facts["nvidia_kernel_module"] = s.get("nvidia-module", "").splitlines()[0] if s.get("nvidia-module") else None
    facts["open_kernel_module"] = "Open Kernel Module" in s.get("nvidia-module", "") if s.get("nvidia-module") else None
    facts["fabricmanager"] = [l for l in s.get("fabricmanager", "").splitlines() if l]
    facts["nvidia_packages"] = sorted(l for l in s.get("nvidia-packages", "").splitlines()
                                      if l and "not installed" not in l and not l.startswith("error"))
    return facts


# ---------------------------------------------------------------------------
# Cluster
# ---------------------------------------------------------------------------


def parse_cluster(raw: str) -> dict:
    cv = _load_json(os.path.join(raw, "clusterversion.json")) or {}
    nodes = (_load_json(os.path.join(raw, "nodes.json")) or {}).get("items", [])
    csvs = (_load_json(os.path.join(raw, "csvs.json")) or {}).get("items", [])
    cps = (_load_json(os.path.join(raw, "clusterpolicy.json")) or {}).get("items", [])
    scs = (_load_json(os.path.join(raw, "storageclasses.json")) or {}).get("items", [])
    infra = _load_json(os.path.join(raw, "infrastructure.json")) or {}
    out = {
        "version": (cv.get("status") or {}).get("desired", {}).get("version"),
        "channel": (cv.get("spec") or {}).get("channel"),
        "cluster_id": (cv.get("spec") or {}).get("clusterID"),
        "platform": ((infra.get("status") or {}).get("platformStatus") or {}).get("type"),
        "topology": (infra.get("status") or {}).get("controlPlaneTopology"),
        "operators": [],
        "gpu_operator": None,
        "storage_classes": [],
        "nodes": [],
    }
    for c in csvs:
        name = c["metadata"]["name"]
        if re.match(r"^(gpu-operator-certified|nfd|sriov-network-operator|nvidia-network-operator|"
                    r"node-healthcheck|local-storage-operator|lvms-operator|odf-operator)", name):
            out["operators"].append({"name": name, "namespace": c["metadata"]["namespace"],
                                     "phase": (c.get("status") or {}).get("phase")})
    if cps:
        cp = cps[0]
        spec = cp.get("spec") or {}
        out["gpu_operator"] = {
            "clusterpolicy_state": (cp.get("status") or {}).get("state"),
            "driver": {k: (spec.get("driver") or {}).get(k) for k in ("enabled", "version", "kernelModuleType", "useOpenKernelModules", "rdma")},
            "cdi": spec.get("cdi"),
            "mig_strategy": (spec.get("mig") or {}).get("strategy"),
            "dcgm_enabled": (spec.get("dcgm") or {}).get("enabled"),
            "dcgm_exporter_enabled": (spec.get("dcgmExporter") or {}).get("enabled"),
            "gds_enabled": (spec.get("gds") or {}).get("enabled"),
        }
    for sc in scs:
        ann = sc["metadata"].get("annotations") or {}
        out["storage_classes"].append({
            "name": sc["metadata"]["name"], "provisioner": sc.get("provisioner"),
            "default": ann.get("storageclass.kubernetes.io/is-default-class") == "true",
            "volume_binding_mode": sc.get("volumeBindingMode")})
    for n in nodes:
        md, st = n["metadata"], n.get("status") or {}
        labels = md.get("labels") or {}
        roles = sorted(k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/"))
        info = st.get("nodeInfo") or {}
        gpu_labels = {k.split("/", 1)[1]: v for k, v in labels.items() if k.startswith("nvidia.com/")}
        out["nodes"].append({
            "name": md["name"],
            "roles": roles,
            "instance_type": labels.get("node.kubernetes.io/instance-type"),
            "zone": labels.get("topology.kubernetes.io/zone"),
            "os_image": info.get("osImage"),
            "kernel": info.get("kernelVersion"),
            "container_runtime": info.get("containerRuntimeVersion"),
            "kubelet": info.get("kubeletVersion"),
            "unschedulable": bool((n.get("spec") or {}).get("unschedulable")),
            "ready": any(c.get("type") == "Ready" and c.get("status") == "True" for c in st.get("conditions") or []),
            "gpu_allocatable": (st.get("allocatable") or {}).get("nvidia.com/gpu"),
            "gpu_capacity": (st.get("capacity") or {}).get("nvidia.com/gpu"),
            "extended_resources": {k: v for k, v in (st.get("allocatable") or {}).items()
                                   if "/" in k and not k.startswith("hugepages")},
            "nvidia_pci_present": labels.get("feature.node.kubernetes.io/pci-10de.present") == "true",
            "gpu_labels": {k: gpu_labels[k] for k in sorted(gpu_labels)
                           if k.startswith(("gpu.product", "gpu.count", "gpu.memory", "gpu.family", "gpu.compute",
                                            "cuda.driver", "cuda.runtime", "mig.", "gpu.deploy.driver", "gpu.present",
                                            "gpu.machine", "gpu.sharing"))},
            "taints": [f"{t.get('key')}={t.get('value', '')}:{t.get('effect')}" for t in (n.get("spec") or {}).get("taints") or []],
        })
    return out


def build(root: str) -> dict:
    raw = os.path.join(root, "raw")
    if not os.path.isdir(raw):
        raise UserError(f"{root} has no raw/ directory")
    meta = _load_json(os.path.join(root, "collection.json")) or {}
    inv = {"schema": "rhcos-gpu-bench/inventory/v1", "collection": meta,
           "cluster": parse_cluster(os.path.join(raw, "cluster")), "gpu_nodes": {}}
    nodes_dir = os.path.join(raw, "nodes")
    for name in sorted(os.listdir(nodes_dir)) if os.path.isdir(nodes_dir) else []:
        d = os.path.join(nodes_dir, name)
        smi = parse_smi_xml(_read(os.path.join(d, "nvidia-smi-q.xml")))
        topo = parse_topo(_read(os.path.join(d, "topo.txt")))
        facts = parse_node_facts(_read(os.path.join(d, "node-facts.txt")))
        by_bdf = {}
        for g in facts.get("gpu_pcie") or []:
            by_bdf[g["bdf"].lower()[-12:]] = g.get("numa")
        for g in smi.get("gpus", []):
            bdf = (g.get("pci_bus_id") or "").lower()[-12:]
            g["numa_node"] = by_bdf.get(bdf)
        inv["gpu_nodes"][name] = {
            "nvidia_smi": smi,
            "topology": topo,
            "nvlink": parse_nvlink(_read(os.path.join(d, "nvlink.txt"))),
            "host": facts,
            "collected": sorted(f for f in os.listdir(d)),
        }
    return inv


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def summary(inv: dict) -> str:
    c = inv["cluster"]
    out = ["# Inventory summary", ""]
    meta = inv.get("collection") or {}
    out.append(f"Collected {meta.get('collected_at', '?')} by rhcos-gpu-bench {meta.get('toolkit_version', '?')}.")
    out.append("")
    if meta.get("target") == "rhel":
        out.append("Standalone server (Mode R): no OpenShift cluster.")
        return "\n".join(out + _gpu_node_sections(inv))
    out.append("## Cluster")
    out.append("")
    out.append(f"- OpenShift {c.get('version')} ({c.get('channel') or 'no channel'}), platform {c.get('platform')}, "
               f"control plane topology {c.get('topology')}")
    gpo = c.get("gpu_operator")
    ops = ", ".join(f"{o['name']} ({o['phase']})" for o in c.get("operators", [])) or "none found"
    out.append(f"- Operators: {ops}")
    if gpo:
        drv = gpo["driver"]
        out.append(f"- ClusterPolicy: state {gpo.get('clusterpolicy_state')}, driver enabled {drv.get('enabled')}, "
                   f"kernel module type {drv.get('kernelModuleType') or ('open' if drv.get('useOpenKernelModules') else 'default')}, "
                   f"MIG strategy {gpo.get('mig_strategy')}, DCGM {gpo.get('dcgm_enabled')}")
    else:
        out.append("- ClusterPolicy: not found (GPU Operator not installed or not readable)")
    sc = ", ".join(f"{s['name']}{' (default)' if s['default'] else ''}" for s in c.get("storage_classes", []))
    out.append(f"- Storage classes: {sc or 'none'}")
    out.append("")
    out.append("## Nodes")
    out.append("")
    out.append("| Node | Roles | Instance | Ready | Cordoned | GPUs alloc | GPU product | OS |")
    out.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for n in c.get("nodes", []):
        out.append(f"| {n['name']} | {','.join(n['roles'])} | {n.get('instance_type') or '-'} | "
                   f"{'yes' if n['ready'] else 'no'} | {'yes' if n['unschedulable'] else 'no'} | "
                   f"{n.get('gpu_allocatable') or '-'} | {n['gpu_labels'].get('gpu.product', '-')} | {n.get('os_image')} |")
    out += _gpu_node_sections(inv)
    return "\n".join(out)


def _gpu_node_sections(inv: dict) -> list:
    out = []
    server = (inv.get("collection") or {}).get("target") == "rhel"
    for name, g in inv.get("gpu_nodes", {}).items():
        smi, host, topo = g["nvidia_smi"], g["host"], g["topology"]
        out += ["", f"## GPU node {name}", ""]
        if smi:
            out.append(f"- Driver {smi.get('driver_version')}, CUDA {smi.get('cuda_version')}, {smi.get('attached_gpus')} GPU(s)")
            for gpu in smi.get("gpus", []):
                out.append(f"  - {gpu['pci_bus_id']}: {gpu['name']} ({gpu.get('architecture')}), {gpu.get('memory_total')}, "
                           f"PCIe gen {gpu.get('pcie_gen_current')}/{gpu.get('pcie_gen_max')} "
                           f"x{gpu.get('pcie_width_current')}/x{gpu.get('pcie_width_max')} (current/max), NUMA {gpu.get('numa_node')}, "
                           f"MIG {gpu.get('mig_mode') or 'not supported'}, ECC {gpu.get('ecc_mode')}, power limit {gpu.get('power_limit')}")
        else:
            out.append("- nvidia-smi: not collected " + ("(is the NVIDIA driver installed?)" if server
                                                          else "(no driver pod on the node?)"))
        if topo:
            out.append(f"- GPU interconnect: {', '.join(topo.get('gpu_link_types') or []) or 'single GPU'}"
                       f"{' (NVLink)' if topo.get('nvlink') else ''}")
        if host:
            osd = host.get("os") or {}
            dep = osd.get("deployment") or {}
            cpu = host.get("cpu") or {}
            rhel = "" if "Red Hat Enterprise Linux" in (osd.get("name") or "") else f" (RHEL {osd.get('rhel_version')})"
            out.append(f"- Host: {osd.get('name')} {osd.get('version')}{rhel}, kernel {host.get('kernel')}")
            out.append(f"- CPU: {cpu.get('Model name')}, {cpu.get('Socket(s)')} socket(s), {cpu.get('CPU(s)')} CPUs, "
                       f"{cpu.get('NUMA node(s)')} NUMA node(s); memory {round((host.get('memory_kb') or 0) / 1048576, 1)} GiB")
            # rpm-ostree state exists on RHCOS only; a RHEL server lists its NVIDIA packages instead.
            if dep:
                out.append(f"- Layered packages: {', '.join(dep.get('layered_packages') or []) or 'none'}; "
                           f"local overrides: {'yes' if dep.get('local_overrides') else 'none'}")
            out.append(f"- Kernel module: {'open' if host.get('open_kernel_module') else 'proprietary' if host.get('open_kernel_module') is False else 'unknown'}"
                       f"; modules loaded: {', '.join(host.get('kernel_modules') or []) or 'none'}")
            engines = f"podman {host.get('podman_version') or 'not installed'}"
            if host.get("crio_version") or not server:
                engines += f"; CRI-O {host.get('crio_version') or 'not found'}"
            out.append(f"- SELinux {host['selinux'].get('mode')}, container_use_devices "
                       f"{host['selinux'].get('container_use_devices')}; {engines}")
            out.append(f"- CDI kinds: {', '.join(host.get('cdi_kinds') or []) or 'none'}; "
                       f"driver root libcuda: {'yes' if host.get('driver_root_libcuda') else 'no'}")
            nics = len(host.get("pci_mellanox") or []), len(host.get("pci_efa") or []), len(host.get("infiniband_ports") or [])
            out.append(f"- High-speed network: {nics[0]} Mellanox PCI function(s), {nics[1]} EFA device(s), {nics[2]} RDMA port(s)")
            if server:
                out.append(f"- NVIDIA packages: {', '.join(host.get('nvidia_packages') or []) or 'none found by rpm'}")
                daemons = host.get("fabricmanager") or []

                def state(name):
                    return "running" if any(name in line for line in daemons) else "not running"
                out.append(f"- Daemons: nvidia-persistenced {state('nvidia-persistenced')}, "
                           f"nv-fabricmanager {state('nv-fabricmanager')} (needed only with NVSwitch)")
        else:
            out.append("- Host facts: not collected (skipped with HOST_FACTS=0, or oc debug was not permitted)")
        for problem in fabric_problems(smi or {}):
            out.append(f"- **Not ready:** {problem}")
    out.append("")
    return out


def _cmd(args) -> int:
    inv = build(args.dir)
    with open(os.path.join(args.dir, "inventory.json"), "w", encoding="utf-8") as fh:
        json.dump(inv, fh, indent=2)
    text = summary(inv)
    with open(os.path.join(args.dir, "summary.md"), "w", encoding="utf-8") as fh:
        fh.write(text)
    print(text)
    return 0


def _cmd_fabric(args) -> int:
    with open(args.xml, encoding="utf-8", errors="replace") as fh:
        problems = fabric_problems(parse_smi_xml(fh.read()))
    for p in problems:
        print(p)
    return 1 if problems else 0


def register(sub) -> None:
    p = sub.add_parser("smi-fabric", help="list GPUs whose NVSwitch fabric is not ready (exit 1 if any)")
    p.add_argument("xml")
    p.set_defaults(func=_cmd_fabric)
    p = sub.add_parser("inventory-build", help="build inventory.json and summary.md from raw collection")
    p.add_argument("dir")
    p.set_defaults(func=_cmd)
