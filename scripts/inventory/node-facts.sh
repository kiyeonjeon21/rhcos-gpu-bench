#!/bin/bash
# Read-only host facts, run as root inside `chroot /host` on a node, or directly on a standalone
# server (Mode R).
# Prints "### <section>" headers followed by raw command output; benchlib/inventory.py parses it.
# Nothing here writes to the host.
sec() { printf '### %s\n' "$1"; }
# Output always ends with exactly one newline, so the next section header starts its own line.
run() {
  local out
  out="$("$@" 2>&1)" || true
  printf '%s\n' "$out"
}

sec os-release
run cat /etc/os-release
sec rpm-ostree
run rpm-ostree status --booted --json
sec uname
run uname -a
sec cmdline
run cat /proc/cmdline
sec lscpu
run lscpu --json
sec meminfo
run grep -E '^(MemTotal|HugePages_Total|HugePages_Free|Hugepagesize)' /proc/meminfo
sec numa
for n in /sys/devices/system/node/node[0-9]*; do [ -d "$n" ] && echo "$(basename "$n") cpus=$(cat "$n/cpulist") mem_kb=$(awk '/MemTotal/{print $4}' "$n/meminfo")"; done
sec pci-nvidia
run lspci -D -nn -d 10de:
sec pci-network
run lspci -D -nn -d 15b3:
sec pci-efa
run lspci -D -nn -d 1d0f:efa0
sec gpu-numa
for d in /sys/bus/pci/devices/*; do
  [ "$(cat "$d/vendor" 2>/dev/null)" = 0x10de ] || continue
  case "$(cat "$d/class")" in 0x030000 | 0x030200) ;; *) continue ;; esac
  echo "$(basename "$d") numa=$(cat "$d/numa_node") link=$(tr ' ' _ <"$d/current_link_speed" 2>/dev/null)x$(cat "$d/current_link_width" 2>/dev/null) max=$(tr ' ' _ <"$d/max_link_speed" 2>/dev/null)x$(cat "$d/max_link_width" 2>/dev/null)"
done
sec iommu
run sh -c 'ls /sys/kernel/iommu_groups | wc -l'
sec ib
for d in /sys/class/infiniband/*; do [ -d "$d" ] && for p in "$d"/ports/*; do echo "$(basename "$d") port=$(basename "$p") state=$(cat "$p/state") rate=$(cat "$p/rate") link=$(cat "$p/link_layer")"; done; done
sec netdev
run ip -br link
sec lsblk
run lsblk -J -b -o NAME,TYPE,SIZE,ROTA,MODEL,MOUNTPOINT,FSTYPE
sec mounts-var
run findmnt -J -o TARGET,SOURCE,FSTYPE,SIZE,AVAIL --target /var
sec selinux
run getenforce
run getsebool container_use_devices
sec podman
run podman version --format json
sec crio
run crio --version
sec cdi
for f in /var/run/cdi/* /etc/cdi/*; do [ -f "$f" ] && echo "$f $(stat -c %s "$f")"; done
sec cdi-kinds
for f in /var/run/cdi/*.json /etc/cdi/*.json; do [ -f "$f" ] && grep -o '"kind": *"[^"]*"' "$f"; done
for f in /var/run/cdi/*.yaml /etc/cdi/*.yaml; do [ -f "$f" ] && grep -E '^kind:' "$f"; done
sec driver-root
for d in /run/nvidia/driver/usr/lib64 /run/nvidia/driver/usr/lib/x86_64-linux-gnu /usr/lib64; do ls "$d"/libcuda.so.* 2>/dev/null; done
ls -1 /run/nvidia/driver/usr/bin/nvidia-smi 2>/dev/null
sec dev-nvidia
run sh -c 'ls -l /dev/nvidia* /dev/infiniband 2>/dev/null'
sec modules
run sh -c "lsmod | grep -E '^(nvidia|nvidia_uvm|nvidia_modeset|nvidia_peermem|nvidia_fs|gdrdrv|mlx5_core|ib_core|efa)\\b'"
sec nvidia-module
run cat /proc/driver/nvidia/version
sec nvidia-params
run sh -c 'grep -E "^(EnableStreamMemOPs|NVreg_OpenRmEnableUnsupportedGpus)" /proc/driver/nvidia/params'
sec fabricmanager
# -f: the process name pgrep matches by default is cut to 15 characters, too short for either
# daemon. The [n] keeps this sh -c command line from matching itself.
run sh -c 'pgrep -a -f "[n]v-fabricmanager"; pgrep -a -f "[n]vidia-persistenced"'
sec nvidia-packages
run sh -c "rpm -qa --qf '%{NAME}-%{VERSION}-%{RELEASE}\n' 'nvidia-*' 'kmod-nvidia*' 'cuda-drivers*' 'datacenter-gpu-manager*' 'libnvidia-*' 2>/dev/null"
sec time
run date -u +%Y-%m-%dT%H:%M:%SZ
